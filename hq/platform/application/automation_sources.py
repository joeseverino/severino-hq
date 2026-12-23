"""Asking HQ's runner which playbooks its repository declares whenever that
repository's default branch moves, and storing what it found as a scan result
HQ judged.

Nothing is fetched here: the worker reads the repository with the token only it
holds and reports over the bridge. A proposal is never adopted and never
runnable. How the scan reads a repository: docs/Architecture.md, "Scanning
the playbooks".

A playbook whose sidecar says ``previews_head`` is previewed at each new head
of that branch too, declared as a sequence (``HEAD``): the preview HQ asks for
itself on the machines the playbook names, with the head as its revision;
your approval, once that preview shows a change; and the run that applies it
(``automation_runs.apply_preview``). As Argo CD diffs each commit and waits
for a sync, a merge reaches its machines only through a press. Each step is
read from the runs filed under the playbook's record: docs/Architecture.md,
"Applying each head".
"""

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, Any

from django.db.models import OuterRef, Subquery
from django.utils import timezone
from django.utils.text import Truncator
from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane import models, playbook_models
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KIND
lazy from hq.domains.control_plane.provider_adapters.automation import SOURCE_KIND
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.models import AuditLog

from .asks import DONE, IDLE, Standing
from .automation_manifest import REVISION_INPUT as REVISION, DottedName, OperationManifest, ProcedureTerms, selects
from .command_fields import Checked, Reason, RequiredText
from .contracts import Closed
from .derivations import derivation
from .derived_inputs import QUEUE_READS
from .findings.steps import Do, Yours
from .host_recap import RECAP, RECAP_KIND
from .labels import dotted, short_commit
from .linked import Linked
from .page_body import Notice
from .projection import projected, read_once
from .security import Capability, Principal, internal_principal
from .sequence_steps import PERSON, Flow
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec
from .titled import Titled
from .ui import ended
lazy from . import asks, automation_adoption, held_answer, pages
lazy from .action_links import Press, offer
lazy from .approval_review import asked, change_cell, grouped, marked
lazy from .automation_runs import (
    CHECK,
    READ_PROFILE,
    access_words,
    applying,
    capability_name,
    manifest_of,
    operation_registry,
    queue_own,
    reads,
    resource_key,
)
lazy from .automation_verdict import OUTDATED, outdated, run_in_way
lazy from .automation_workers import machines_cell
lazy from .cadence import ask, automation_standing
lazy from .command_routes import command_url
lazy from .findings.rules import rule_for
lazy from .github_estate import repository_for
lazy from .infrastructure import ManagedResourceCommand, save_sourced
lazy from .playbook_reach import reachable
lazy from .record_errors import RecordNotFound
lazy from .resource_operations import Prepared, asked_fields, enqueue
lazy from .routes import reverse
lazy from .run_evidence import stated
lazy from .tables import Cell, DataTable, Field as Column, Row
lazy from .work_runs import run_url, standings

if TYPE_CHECKING:
    from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal

    from .approval_review import ChangePreview
    from .automation_adoption import PlaybookChange
    from .pages import PageAction

# HQ's own act of asking for a scan, as its audit rows name it.
SCAN = Titled("automation.source.scan", "Asked for a scan of the playbooks")
# The page the source's and its playbooks' commands belong to.
PLAYBOOKS = "control_plane:playbooks"
# The one source's record: the repository is the host's configuration, so
# HQ knows of one source and never which repository it is.
SOURCE_KEY = "automation-source"
# As the bridge contract's ``ScannedProcedure`` bounds a procedure's problems.
PROBLEM_LIMIT = 500
MOST_PROBLEMS = 20


def _pattern(value: str) -> str:
    try:
        re.compile(value)
    except re.error:
        raise ValueError from None
    return value


class InputBound(Closed):
    """What Ansible's argument spec cannot say of a text input: the shape it
    must have and how long it may be."""

    model_config = ConfigDict(frozen=True, strict=True)

    pattern: Annotated[
        RequiredText,
        StringConstraints(max_length=500),
        Checked(_pattern, Reason("input_pattern", "must be a regular expression")),
    ]
    max_length: Annotated[int, Field(ge=1, le=4096)]


class ProcedureDeclaration(ProcedureTerms):
    """A procedure's sidecar (``<name>.hq.yml`` beside ``<name>.yml``): what
    HQ needs to know of it that Ansible has no word for. Its title, its
    preconditions and verification and its inputs' types are Ansible's own,
    read from the playbook and its roles."""

    # A sidecar that names none escalates through none; a manifest says so
    # outright, since an extension's author writes it by hand.
    privilege: DottedName | None = None
    # The bounds of each text input its roles' argument specs declare, by name.
    inputs: dict[Annotated[str, StringConstraints(pattern=r"^[a-z_][a-z0-9_]{0,63}$")], InputBound] = Field(
        default_factory=dict
    )


def _declaration_problems(declaration: Any) -> list[str]:
    if declaration is None:
        return []
    try:
        # As JSON, which the sidecar was read into: a list is a strict tuple there.
        ProcedureDeclaration.model_validate_json(json.dumps(declaration))
    except ValidationError as exc:
        return [
            Truncator(
                ended(f"Its sidecar's {'.'.join(str(part) for part in error['loc']) or 'value'}: {error['msg']}")
            ).chars(PROBLEM_LIMIT)
            for error in exc.errors(include_url=False)
        ]
    return []


def _unknown_rules(declaration: Any) -> list[str]:
    """Each finding rule a sidecar names that HQ raises none of."""

    if not isinstance(declaration, dict):
        return []
    return [
        f"Its sidecar's {field} names {rule}, which is no finding HQ raises."
        for field in ("fixes", "investigates")
        if isinstance(rules := declaration.get(field), list)
        for rule in rules
        if isinstance(rule, str) and rule_for(rule) is None
    ]


def judged(procedures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each procedure as the worker reported it, with every way HQ finds it
    falls short of a procedure it could adopt added to its problems."""

    ids = Counter(
        procedure["declaration"].get("id") for procedure in procedures if isinstance(procedure.get("declaration"), dict)
    )
    found = []
    for procedure in procedures:
        problems = [*procedure["problems"], *_declaration_problems(procedure["declaration"])]
        declaration = procedure["declaration"]
        named = declaration.get("id") if isinstance(declaration, dict) else None
        if isinstance(named, str) and ids[named] > 1:
            problems.append(f"Another sidecar names the id {named} too.")
        problems += _unknown_rules(declaration)
        found.append({**procedure, "problems": problems[:MOST_PROBLEMS]})
    return found


def proposal(catalog: dict[str, Any]) -> SourceProposal:
    """What one scan found, held to the bridge contract at its door, as HQ
    judges it, unsaved."""

    verification = catalog["verification"]
    return playbook_models.SourceProposal(
        repository=catalog["repository"],
        branch=catalog["branch"],
        revision=catalog["revision"],
        verified=verification["verified"],
        verification_reason=verification["reason"],
        author=verification["author"],
        procedures=judged(catalog["procedures"]),
        files=catalog["files"],
        unpinned=catalog["unpinned"],
        reaches=catalog["reaches"],
    )


def propose(operation: OperationRequest, catalog: dict[str, Any]) -> SourceProposal:
    """Store what one scan found."""

    found = proposal(catalog)
    found.operation = operation
    found.save(force_insert=True)
    return found


def _source(principal: Principal) -> ManagedResource:
    if not models.ManagedResource.objects.filter(key=SOURCE_KEY).exists():
        save_sourced(
            ManagedResourceCommand(key=SOURCE_KEY, kind=SOURCE_KIND, spec={"named_by": "host"}), principal=principal
        )
    return models.ManagedResource.objects.select_for_update().get(key=SOURCE_KEY)


def _head(newest: SourceProposal | None) -> str:
    """The head of the default branch of the repository ``newest`` names, as
    HQ last read it; "" for none."""

    found = repository_for(newest.repository) if newest is not None and newest.repository else None
    return str(((found.head if found else None) or {}).get("sha", ""))


def source_head() -> str:
    """The head of the source's default branch, as HQ last read it; "" while
    no scan result names its repository, or HQ has not read that."""

    return _head(automation_adoption.scan_result())


def _moved_past(newest: SourceProposal | None) -> str | None:
    """The head of the source's default branch when the newest scan result
    is not of it; "" while no scan result names its repository, so one is
    due; None when it is of the head, or the head was not read."""

    if newest is None or not newest.repository:
        return ""
    head = _head(newest)
    return head if head and head != newest.revision else None


def scan_when_due(*, principal: Principal) -> OperationRequest | None:
    """``queue_scan`` as HQ, ``principal``, when the source's default branch
    has moved past the newest scan result's commit, or no scan result names
    its repository yet; once a day for each head, so a scan that failed is
    tried again the next day.

    Asked once a reading of the repositories is stored, which a push to the
    repository makes due, so a push is scanned with nobody asking.
    """

    head = _moved_past(automation_adoption.scan_result())
    if head is None:
        return None
    return queue_scan(principal=principal, once=f"scan:{head or 'unnamed'}:{timezone.now().date().isoformat()}")


def queue_scan(*, principal: Principal, once: str) -> OperationRequest | None:
    """Queue one scan of the automation source asked by ``principal``, once
    for ``once``, and ring for the worker; the scan queued, else None: one
    already waits, or no worker would take it. Its door binds it as ``SCAN``."""

    # A scan no worker will take would wait for nothing: the finding that
    # says so (``automation_findings``) carries how to set one up.
    if automation_standing(READ_PROFILE).cannot("scan"):
        return None

    def prepare() -> Prepared:
        resource = _source(principal)
        return resource, asked_fields(principal, reason="", generation=resource.generation)

    operation, created = enqueue(models.OperationRequest.Action.SCAN, prepare, once=once)
    if not created:
        return None
    # The worker pulls the scan over the bridge; the ring only says one
    # waits, and only once it is stored for the claim to find.
    ask(doorbell="automation")
    return operation


# ----------------------------------------------------------- how it stands


@dataclass(frozen=True, slots=True)
class Reviewed:
    """One proposal as a person decides on it: each playbook it changes,
    what adopting them changes, each way that lets a run do more, and every
    reason HQ will not adopt it."""

    proposal: SourceProposal
    # None when nothing of it waits.
    preview: ChangePreview | None
    # Whether no scan result is newer, so it is the one there is to decide on.
    newest: bool
    changes: tuple[PlaybookChange, ...] = ()
    widens: tuple[str, ...] = ()
    # What no playbook's row of ``preview`` carries, said above it: the ways
    # it widens and the commit's own reasons HQ won't adopt it.
    unmarked: tuple[str, ...] = ()
    unplaced: tuple[str, ...] = ()
    # Every reason HQ will not adopt it, each playbook's by its sidecar.
    refused: tuple[str, ...] = ()
    # Each held run adopting it ends, as its card says it and its page, while it waits.
    ends: tuple[tuple[str, str], ...] = ()

    @property
    def revision(self) -> str:
        return short_commit(self.proposal.revision)

    @property
    def adopted(self) -> bool:
        """Whether every playbook of it is adopted as it reads, or rejected, so nothing of it waits."""

        return not self.changes

    @property
    def pending(self) -> bool:
        """Whether it waits for a person: the newest scan result, with a
        change neither adopted nor rejected."""

        return self.newest and not self.adopted and self.proposal.rejected_at is None


def scan_notices(scan: Reviewed) -> tuple[Notice, ...]:
    """Why HQ will adopt nothing of a scanned commit, whatever its playbooks
    are, and each held run adopting it ends, linked to the request it is decided on."""

    return (
        *((Notice("HQ can't adopt this commit", scan.unplaced, tone="error"),) if scan.unplaced else ()),
        *(
            (Notice("Adopting ends these held requests", tuple(Linked(said, url) for said, url in scan.ends)),)
            if scan.ends
            else ()
        ),
    )


@dataclass(frozen=True, slots=True)
class SourceStanding:
    """Where the automation source stands: its newest scan and how it went,
    the newest proposal reviewed, and the catalog adopted now."""

    scan: OperationRequest | None
    # How the newest scan that ended went: whether HQ's worker reached the
    # repository.
    reach: Standing
    proposal: Reviewed | None
    catalog: AdoptedCatalog | None
    procedures: tuple[Any, ...]

    @property
    def revision(self) -> str:
        return short_commit(self.catalog.revision) if self.catalog else ""

    @property
    def pending(self) -> Reviewed | None:
        """The newest proposal, while it waits for a person to adopt or reject it."""

        return self.proposal if self.proposal is not None and self.proposal.pending else None


def reviewed(proposal: SourceProposal) -> Reviewed:
    """``proposal`` as a person decides on it, compared with the catalog adopted now."""

    planned = automation_adoption.judged(proposal.pk)
    newest = automation_adoption.scan_result() == proposal
    if not planned.changes:
        return Reviewed(proposal, None, newest)
    compared = planned.compared
    # A playbook HQ can't adopt is marked as one that widens is, its row
    # saying why.
    unadoptable = tuple(f"{named} can't be adopted." for named in planned.unadoptable)
    shown, unmarked = marked(
        grouped(compared["before"], compared["after"], label="Changes"), (*planned.widens, *unadoptable)
    )
    return Reviewed(
        proposal,
        shown,
        newest,
        changes=planned.changes,
        widens=planned.widens,
        unmarked=tuple(each for each in unmarked if each not in unadoptable),
        unplaced=planned.unplaced,
        refused=planned.refused,
        ends=_ends() if newest and proposal.rejected_at is None else (),
    )


# What ends a held run of a playbook the scan that waits changes (``waiting_changes``).
ADOPTING = "the waiting playbook changes are adopted"


def _moved_by(changes: tuple[PlaybookChange, ...]) -> frozenset[str]:
    """Each playbook adopting ``changes`` moves under a run asked of it, by
    id: one changed or removed that HQ can adopt."""

    return frozenset(change.key for change in changes if change.change != "added" and not change.problems)


@projected
def waiting_changes() -> frozenset[str]:
    """Each playbook adopting the scan that waits for a person moves, by id,
    so a held run of one ends once it is adopted; none while nothing waits."""

    found = automation_adoption.scan_result()
    if found is None or found.rejected_at is not None:
        return frozenset()
    return _moved_by(automation_adoption.judged(found.pk).changes)


@projected
def adopting_reads(kind: str) -> SourceProposal | None:
    """The scan that waits for a person whose adoption brings a playbook HQ
    runs itself to take ``kind`` (``automation_runs.reads``); None while
    none would, or HQ can't adopt that playbook or the commit."""

    found = automation_adoption.scan_result()
    if found is None or found.rejected_at is not None:
        return None
    planned = automation_adoption.judged(found.pk)
    if planned.unplaced:
        return None
    brings = (change.procedure for change in planned.changes if change.procedure is not None and not change.problems)
    return found if any(reads(automation_adoption.manifest(each), kind) for each in brings) else None


# Derived from what the queue's cards are, which say these same requests, so
# a page drawing it again reads the answer with the page's others.
@derivation("automation.adopting_ends", reads=QUEUE_READS)
def _ends() -> tuple[tuple[str, str], ...]:
    """Each held run adopting the scan that waits ends, as its card says it and its page."""

    runs = {capability_name(key) for key in waiting_changes()}
    if not runs:
        return ()
    return tuple(
        (str(asked(held)), reverse("approvals:request", kwargs={"approval_id": held.id}))
        for held in held_answer.pending(principal=internal_principal("playbooks"), limit=None)
        if held.capability in runs
    )


def standing(proposal: int | None = None) -> SourceStanding:
    """Where the automation source stands, with the proposal ``proposal``
    reviewed, or the newest one when none is named; RecordNotFound for a
    proposal it no longer holds."""

    found = automation_adoption.scan_result(proposal)
    if proposal is not None and found is None:
        raise RecordNotFound("No scan result has that ID.")
    asked = models.OperationRequest.objects.filter(resource__key=SOURCE_KEY, action=models.OperationRequest.Action.SCAN)
    scans = asked.select_related("resource").order_by("-created_at")
    scan = scans.first()
    # While a newer scan has not ended, started or not, what the page says of
    # the repository's reach is still the last one that ended.
    reached = scans.exclude(state__in=UNENDED).first() if scan is not None and scan.state in UNENDED else scan
    catalog = automation_adoption.adopted()
    return SourceStanding(
        scan=scan,
        reach=standings((reached,))[0] if reached is not None else asks.Standing(),
        proposal=reviewed(found) if found is not None else None,
        catalog=catalog,
        procedures=automation_adoption.procedures(catalog.digest) if catalog else (),
    )


def adopted_revision() -> str:
    """The commit of the newest adoption, by the characters a page names it by; empty before any."""

    catalog = automation_adoption.adopted()
    return short_commit(catalog.revision) if catalog else ""


def entry_url(proposal: SourceProposal) -> str:
    """The audit entry that records what a scan read, which says what it
    changes and offers a person's decision on it; the scan's run page for
    one read before its rows were kept."""

    entry = (
        AuditLog.objects.filter(
            object_type=audited_labels()[playbook_models.SourceProposal],
            object_id=str(proposal.pk),
            action=AuditLog.Action.CREATED,
        )
        .values_list("pk", flat=True)
        .first()
    )
    return reverse("core:audit_detail", args=[entry]) if entry else run_url(str(proposal.operation_id))


def of_audit_entry(event: AuditLog) -> Reviewed | None:
    """The scan result an audit row records being read, reviewed; None for any other row."""

    if event.action != AuditLog.Action.CREATED or event.object_type != audited_labels()[playbook_models.SourceProposal]:
        return None
    found = (
        playbook_models.SourceProposal.objects.filter(pk=int(event.object_id)).first()
        if event.object_id.isdigit()
        else None
    )
    return reviewed(found) if found is not None else None


def _deciding(principal: Principal) -> tuple[bool, bool]:
    """Whether ``principal`` may adopt, and whether they may reject."""

    return (
        offer(Press(automation_adoption.ADOPT), principal) is not None,
        offer(Press(automation_adoption.REJECT), principal) is not None,
    )


def decisions(pending: Reviewed | None, principal: Principal, *, diff: bool) -> tuple[PageAction, ...]:
    """What a person may do about the commit waiting to be adopted, in the
    order the Playbooks page and its scan's audit entry draw them: View diff
    (on the Playbooks page, ``diff``, for a reader of the audit log), Adopt
    all, or Adopt all HQ can while it can't adopt some, and Reject all.
    Nothing when no commit waits."""

    if pending is None or not pending.pending:
        return ()
    proposal = pending.proposal
    adopts, rejects = _deciding(principal)
    shown: list[PageAction | None] = []
    if diff and principal.permits(Capability.READ_AUDIT_LOG):
        shown.append(pages.PageAction("View diff", entry_url(proposal)))
    adoptable = not pending.unplaced and any(not change.problems for change in pending.changes)
    if adoptable and adopts:
        variant = automation_adoption.ADOPTABLE if pending.refused else "all"
        shown.append(pages.PageAction.of(Press(automation_adoption.ADOPT, str(proposal.pk), variant=variant)))
    if rejects:
        shown.append(pages.PageAction.of(Press(automation_adoption.REJECT, str(proposal.pk), variant="all")))
    return tuple(action for action in shown if action is not None)


def playbook_table(
    adopted: tuple[Any, ...], review: Reviewed | None, principal: Principal, *, every: bool = True
) -> DataTable:
    """The table of each playbook adopted (``every``) or only each one
    changed, and each one a waiting scan (``review``) adds, in the order of
    their titles: as adopted, or as the scan would bring it, and while the
    scan waits, how it changes each, with what ``principal`` may do about it."""

    changes = {change.key: change for change in review.changes} if review is not None and review.pending else {}
    adopts, rejects = _deciding(principal)
    rows = [
        _row(procedure, changes.get(procedure.id), review, adopts=adopts, rejects=rejects, adopted=True)
        for procedure in adopted
        if every or procedure.id in changes
    ]
    held = {procedure.id for procedure in adopted}
    rows.extend(
        _row(change.procedure, change, review, adopts=adopts, rejects=rejects, title=change.title)
        for key, change in changes.items()
        if key not in held
    )
    deciding = bool(changes)
    columns = (
        Column("Playbook"),
        Column("Effect", drop=3),
        Column("Runs on", drop=1),
        Column("Access", drop=2),
        *((Column("Status", kind="status"),) if deciding else ()),
    )
    shown = sorted(rows, key=lambda row: row[0])
    return DataTable(
        "Playbooks",
        columns,
        tuple(replace(row, cells=row.cells[: len(columns)]) for _title, row in shown),
        region={"empty": "No playbooks are adopted yet."},
    )


def _row(
    procedure: Any,
    change: PlaybookChange | None,
    review: Reviewed | None,
    *,
    adopts: bool,
    rejects: bool,
    adopted: bool = False,
    title: str = "",
) -> tuple[str, Row]:
    """One playbook's row by its title: ``procedure`` as adopted
    (``adopted``) or as the scan brings it, None for one HQ can't adopt,
    which is its ``title`` alone. Its adopted title links its command's
    page; one the scan brings has no page yet. A change HQ can't adopt says
    why beneath its title."""

    actions: list[PageAction | None] = []
    if change is not None and review is not None:
        sent = {"playbook": change.key}
        if adopts and not change.problems and not review.unplaced:
            actions.append(pages.PageAction.of(Press(automation_adoption.ADOPT, str(review.proposal.pk), sends=sent)))
        if rejects:
            actions.append(pages.PageAction.of(Press(automation_adoption.REJECT, str(review.proposal.pk), sends=sent)))
    kind = change.change if change is not None else ""
    state = change_cell(kind)
    shown = tuple(filter(None, actions))
    data = {"change": kind} if kind else {}
    # Each reason HQ can't adopt it, under its name, where every width shows them.
    refused = tuple(Cell(problem) for problem in change.problems) if change is not None else ()
    if procedure is None:
        # HQ kept nothing of it but its title and its problems, so they stand in for its facts.
        empty = Cell(blank=True)
        return title, Row((Cell(title, lines=refused), empty, empty, empty, state), actions=shown, data=data)
    url = command_url(capability_name(procedure.id)) if adopted else ""
    return procedure.title, Row(
        (
            Cell(procedure.title, url, lines=refused),
            Cell(procedure.effect.label),
            machines_cell(reachable(procedure)),
            Cell(access_words(procedure.privilege)),
            state,
        ),
        actions=shown,
        data=data,
    )


# ------------------------------------------------------- applying each head


# HQ's own ask for the previews of a new head, bound by the sweep that reads it.
PREVIEW_HEAD = Titled("automation.head.preview", "Previewed a new head")


@dataclass(frozen=True)
class HeadWay:
    """A playbook's record, and its way to its machines at the head HQ last read."""

    record: ManagedResource

    @property
    def filed(self) -> str:
        """The key its work at its head is filed under."""

        return _at(self.record.key, self.head)

    @cached_property
    def manifest(self) -> OperationManifest | None:
        found = manifest_of(self.record.spec)
        return found if found is not None and found.previews_head else None

    @cached_property
    def head(self) -> str:
        """The head its newest preview ran at, else the head of its
        repository's default branch; "" for a playbook that previews none.
        A head that changes none of its paths is never previewed, so the
        one previewed before it still stands for it."""

        if not self.manifest:
            return ""
        return _previewed(self.record.key)[0] or read_once("automation_sources.head", source_head)

    @property
    def asked(self) -> tuple[OperationRequest | None, OperationRequest | None]:
        """Its newest preview, however asked, and the apply of that preview."""

        return _previews().get(self.record.key, (None, None))

    @cached_property
    def stands(self) -> tuple[Standing | None, Standing | None]:
        """How its preview and its apply stand, read once for every step."""

        preview, apply = self.asked
        found = standings(each for each in (preview, apply) if each is not None)
        return (found.pop(0) if preview is not None else None), (found.pop(0) if apply is not None else None)

    @cached_property
    def outdated(self) -> bool:
        """Whether its preview is no longer its playbook's (``outdated``)."""

        preview = self.asked[0]
        return preview is not None and outdated(preview.input or {})

    @property
    def passed(self) -> bool:
        preview = self.stands[0]
        return preview is not None and preview.state == DONE and not self.outdated

    @cached_property
    def changes(self) -> str:
        """What its passed preview says would change on each machine, "" where nothing would."""

        preview = self.asked[0]
        if preview is None:
            return ""
        return str(
            dotted(
                *(
                    RECAP_KIND.says(record).clause
                    for each in stated(preview.result or {})
                    if each["kind"] == RECAP
                    for record in each["records"]
                )
            )
        )


def _preview(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview = way.asked[0]
    if preview is None:
        # HQ asks for it as it reads the head; a run on its machines refuses that ask.
        held = run_in_way(way.manifest, way.manifest.hosts) if way.manifest else None
        return Read(Standing(IDLE, held.sentence, url=held.href) if held else Standing(IDLE))
    if way.outdated:
        return Read(Standing(IDLE, OUTDATED, url=run_url(str(preview.pk))))
    standing = way.stands[0] or Standing(IDLE)
    if not way.passed:
        return Read(standing)
    return Read(replace(standing, note=way.changes, word="Passed" if way.changes else "In sync"))


def _approve(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview, apply = way.asked
    if preview is None or not way.passed:
        return Read(Standing(IDLE))
    if not way.changes:
        return Read(Standing(DONE, word="Nothing to approve", ended=preview.completed_at))
    if apply is not None:
        return Read(Standing(DONE, word="Approved", ended=apply.created_at))
    # Its preview's page shows what would change, beside the press that applies it.
    return Read(Standing(IDLE, way.changes, url=run_url(str(preview.pk))), yours=True)


def _apply(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    apply = way.stands[1]
    if apply is not None:
        return Read(apply)
    if way.stands[0] is None or not way.passed or way.changes:
        return Read(Standing(IDLE))
    return Read(Standing(DONE, word="Nothing to apply", ended=way.stands[0].ended))


def _at(key: str, revision: str) -> str:
    return f"{key}@{revision}"


def head_flow(manifest: OperationManifest, bound: Mapping[str, Any]) -> Flow | None:
    """The way a run of ``manifest`` bound as ``bound`` is a step of: its
    playbook's at the revision it runs, so each run of a playbook that
    previews each head stands on that head's way however it was asked, and
    a newer one replaces a failed one; none for any other playbook."""

    revision = (bound.get("parameters") or {}).get(REVISION)
    if not manifest.previews_head or not revision:
        return None
    return HEAD.flow(_at(resource_key(manifest.id), str(revision)))


@projected
def _previews() -> dict[str, tuple[OperationRequest, OperationRequest | None]]:
    """The newest preview of each playbook at the head it last went to, and
    the apply of it, by its record's key: none of the heads before."""

    at_heads = OperationRequest.objects.filter(instance__workflow=HEAD.name, **{f"input__{CHECK}": True})
    newest = at_heads.filter(resource=OuterRef("resource")).order_by("-instance__opened_at", "-created_at")
    found = at_heads.filter(pk=Subquery(newest.values("pk")[:1])).select_related("resource", "approval")
    asked = {applying(each): each for each in found}
    applies = OperationRequest.objects.select_related("resource", "approval").in_bulk(
        asked, field_name="idempotency_key"
    )
    return {each.resource.key: (each, applies.get(once)) for once, each in asked.items() if each.resource}


def _previewed(key: str) -> tuple[str, str]:
    """The head the newest preview of the playbook whose record is ``key``
    ran at, and the playbook's revision it ran as; both "" before any."""

    preview, _apply = _previews().get(key, (None, None))
    ran = (preview.input or {}) if preview is not None else {}
    return str((ran.get("parameters") or {}).get(REVISION, "")), str(ran.get("revision", ""))


def _objects(revision: str) -> dict[str, str] | None:
    """Each file of ``revision`` by its object id, as its newest scan read
    it; None while HQ holds no scan of it."""

    found = (
        playbook_models.SourceProposal.objects.filter(revision=revision).order_by("-pk").values_list("files", flat=True)
    )
    files = found.first()
    return None if files is None else {entry["path"]: entry["object"] for entry in files}


def _due(manifest: OperationManifest, head: str) -> bool:
    """Whether ``head`` changes a path of ``manifest`` since the head it was
    last previewed at, as the scans of the two read them, or the playbook
    was adopted anew since its preview of ``head``: one preview for each
    head and each revision of its playbook. A head not yet scanned waits
    for its scan; one with no preview or scan before it is due."""

    since, revision = _previewed(resource_key(manifest.id))
    if since == head:
        return revision != manifest.revision
    after = _objects(head)
    if after is None:
        return False
    before = _objects(since) if since else None
    if before is None:
        return True
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    return any(selects(manifest.paths, path) for path in changed)


def preview_heads(*, principal: Principal) -> None:
    """Queue, as HQ, ``principal``, a preview of each adopted playbook that
    previews each head, at the head of its repository's default branch,
    once for each head that changes one of its paths and each revision of
    the playbook it runs as. Asked once a reading of the repositories is
    stored, which a push makes due, once the scan of a head is, and once a
    playbook change is adopted or rejected, so a merge is previewed with
    nobody asking. None of a playbook whose change waits for a person
    (``waiting_changes``): adopting or rejecting it would replace it."""

    head = source_head()
    if not head:
        return
    waiting = waiting_changes()
    for manifest in operation_registry().values():
        if not manifest.previews_head or manifest.id in waiting or not _due(manifest, head):
            continue
        parameters = manifest.input_type.model_validate({REVISION: head}).model_dump(mode="json")
        bound = {"operation": manifest.id, "revision": manifest.revision, "parameters": parameters}
        queue_own(
            manifest,
            {**bound, "hosts": list(manifest.hosts), CHECK: True},
            principal=principal,
            once=f"{manifest.id}:check:{head}:{manifest.revision}",
        )


def preview_decided(proposal: SourceProposal) -> None:
    """Ask for a read of ``proposal``'s repository once a person adopted or
    rejected a change it waits with, as its scan's settle asks once it is
    stored: the sweep that answers previews the head as HQ, at the
    playbook's revision as it stands now (``preview_heads``)."""

    ask(reads=(REPOSITORY_KIND,), subject=proposal.repository)


WAITS = Finds(
    "head-change-waits",
    "Merged changes waiting to apply",
    remedy=Yours(
        Do("Read on its preview's page what would change, and apply it there.", label="Open preview"),
        "HQ applies a change to the machines only once you approve it.",
    ),
    clears="its apply runs, or a newer head previews with nothing to change",
    under_way="a merge to its branch changes the machines a playbook runs on once applied",
    failed="its preview or its apply failed",
)

# HQ's sweep asks for it as it reads a new head (``preview_heads``), and a preview runs well inside this.
PREVIEW = StepSpec("Preview", _preview, HOST, waiting="Once HQ reads the new head", stalls_after=timedelta(hours=2))
APPROVE = StepSpec("Approve", _approve, PERSON, finds=WAITS)
APPLY = StepSpec("Apply", _apply, HOST, asked=PERSON)

HEAD = SequenceSpec(
    "head_apply",
    (PREVIEW, APPROVE, APPLY),
    about=lambda way: "Apply the new head",
    record=OPERATION_KIND,
    subject=lambda filed: HeadWay(filed.record),
    # Its preview and its apply each ran at the head they name.
    stands_on=None,
    filed_as=lambda way: way.filed,
    finds=WAITS,
    examples={
        # HQ's preview of the newest head failed, and a person's preview of it passed since, with nothing to change.
        "superseded": Example("head-superseded", "automation-homelab-host_apply"),
        # A head whose change to its playbook waits for a person: HQ previews it once that is decided.
        "waits": Example("head-change-waits", "automation-homelab-host_apply", PREVIEW, IDLE, APPROVE),
        # A person's passed preview of a head, its playbook adopted anew since, and HQ's preview at the playbook
        # as adopted now, passed with changes: yours to approve.
        "adopted": Example(
            "head-previewed-then-adopted", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"
        ),
    },
)
RULES = HEAD.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the playbooks domain declares."""

    return (HEAD,)
