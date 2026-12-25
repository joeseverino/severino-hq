"""Asking HQ's runner which playbooks its repository declares whenever that
repository's default branch moves, and storing what it found as a scan result.

Nothing is fetched here: the worker reads the repository with the token only it
holds and reports over the bridge. A proposal is never adopted and never
runnable. How the scan reads a repository: docs/Architecture.md, "Scanning
the playbooks".

A playbook whose sidecar says ``previews_head`` is previewed at each new head
of that branch too, declared as a sequence (``HEAD``): the preview HQ asks for
itself on the machines the playbook names, with the head as its revision;
your approval, once that preview shows a change; the run that applies it
(``automation_runs.apply_preview``); and, once that succeeds, the release of
the apps its commit changes (``app_release_runs.after_setup``). As Argo CD diffs each commit and waits
for a sync, a merge reaches its machines only through a press. Each step is
read from the runs filed under the playbook's record: docs/Architecture.md,
"Applying each head".
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane import models, playbook_models
lazy from hq.domains.control_plane.observations.github import HISTORY_KEPT
lazy from hq.domains.control_plane.provider_adapters.automation import SOURCE_KIND
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import hqs_own
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.models import AuditLog

from .app_release_runs import after_setup, carries, named_on, release_of, released_since
from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .automation_manifest import REVISION_INPUT as REVISION, selects
from .automation_runs import APPLY as APPLY_PRESS
from .derivations import derivation
from .derived_inputs import QUEUE_READS
from .findings.steps import Do, Yours
from .host_recap import Changes, InSync, NotTold
from .labels import dotted, short_commit
from .linked import Linked
from .page_body import Notice
from .projection import projected, read_once
from .security import Capability, Principal, internal_principal
from .sequence_steps import PERSON, Flow
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec, Then
from .titled import Titled
lazy from . import asks, automation_adoption, held_answer, pages
lazy from .action_links import Press, offer
lazy from .app_releases import APPLIES, UNDOES, UNKNOWN, commits_since
lazy from .app_update_approval import release_said
lazy from .approval_review import asked, change_cell, grouped, marked
lazy from .automation_adoption import AdoptedProcedure, operation_registry
lazy from .automation_runs import (
    CHECK,
    NEVER_STARTED,
    READ_PROFILE,
    capability_name,
    manifest_of,
    queue_own,
    reads,
    resource_key,
    run_title,
)
lazy from .automation_verdict import OUTDATED, outdated, told
lazy from .automation_workers import machines_cell
lazy from .cadence import ask, automation_standing
lazy from .command_routes import command_url
lazy from .entity_links import declared_link
lazy from .github_estate import repositories, repository_for
lazy from .infrastructure import ManagedResourceCommand, save_sourced
lazy from .instance_rows import Carried, Weighed, close_replaced, handed
lazy from .instances import flow_of
lazy from .moments import today
lazy from .pages import told_now
lazy from .playbook_about import terms
lazy from .playbook_reach import reachable
lazy from .record_errors import RecordNotFound
lazy from .resource_operations import Prepared, asked_fields, enqueue, refusal
lazy from .routes import reverse
lazy from .tables import Cell, DataTable, Field as Column, Row
lazy from .ui import counted
lazy from .work_runs import run_url, standings

if TYPE_CHECKING:
    from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal

    from .approval_review import ChangePreview
    from .automation_adoption import AdoptionPlan, PlaybookChange
    from .pages import PageAction

# HQ's own act of asking for a scan, as its audit rows name it.
SCAN = Titled("automation.source.scan", "Asked for a scan of the playbooks")
# The page the source's and its playbooks' commands belong to.
PLAYBOOKS = "control_plane:playbooks"
# The one source's record: the repository is the host's configuration, so
# HQ knows of one source and never which repository it is.
SOURCE_KEY = "automation-source"


def proposal(catalog: dict[str, Any]) -> SourceProposal:
    """What one scan found, as the worker reported it, unsaved: HQ judges it
    when it is read (``automation_adoption.judged``)."""

    verification = catalog["verification"]
    return playbook_models.SourceProposal(
        repository=catalog["repository"],
        branch=catalog["branch"],
        revision=catalog["revision"],
        verified=verification["verified"],
        verification_reason=verification["reason"],
        author=verification["author"],
        procedures=catalog["procedures"],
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
    return queue_scan(principal=principal, once=f"scan:{head or 'unnamed'}:{today()}")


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
    """One proposal as a person decides on it: what adopting it would do
    (``plan``), as its page draws that."""

    plan: AdoptionPlan
    # None when nothing of it waits.
    preview: ChangePreview | None
    # Whether no scan result is newer, so it is the one there is to decide on.
    newest: bool
    # Each way it widens that no playbook's row of ``preview`` carries, said above it.
    unmarked: tuple[str, ...] = ()
    # Each held run adopting it ends, as its card says it and its page, while it waits.
    ends: tuple[tuple[str, str], ...] = ()

    @property
    def revision(self) -> str:
        return short_commit(self.plan.proposal.revision)

    def commits(self, *keys: str) -> dict[str, dict[str, Any]]:
        """The commits adopting it lets run (``commits_between``): those since
        the one each playbook it changes, or each of ``keys``, was adopted from."""

        plan, catalog = self.plan, automation_adoption.adopted()
        since = (
            plan.before[each.key].revision if each.key in plan.before else catalog.revision if catalog else ""
            for each in plan.changes
            if each.change != "removed" and (not keys or each.key in keys)
        )
        return commits_between(filter(None, since), plan.proposal.revision)

    @property
    def adopted(self) -> bool:
        """Whether every playbook of it is adopted as it reads, or rejected, so nothing of it waits."""

        return not self.plan.changes

    @property
    def pending(self) -> bool:
        """Whether it waits for a person: the newest scan result, with a
        change neither adopted nor rejected."""

        return self.newest and not self.adopted and self.plan.proposal.rejected_at is None


def scan_notices(scan: Reviewed) -> tuple[Notice, ...]:
    """Why HQ will adopt nothing of a scanned commit, whatever its playbooks
    are, and each held run adopting it ends, linked to the request it is decided on."""

    return (
        *((Notice("HQ can't adopt this commit", scan.plan.unplaced, tone="error"),) if scan.plan.unplaced else ()),
        *(
            (Notice("Adopting ends these held requests", ends),)
            if (ends := tuple(Linked(said, url) for said, url in scan.ends if told_now(url)))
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
    procedures: tuple[AdoptedProcedure, ...]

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
        return Reviewed(planned, None, newest)
    compared = planned.compared
    # A playbook HQ can't adopt is marked as one that widens is, its row
    # saying why.
    unadoptable = tuple(f"{named} can't be adopted." for named in planned.unadoptable)
    shown, unmarked = marked(
        grouped(compared["before"], compared["after"], label="Changes"), (*planned.widens, *unadoptable)
    )
    return Reviewed(
        planned,
        shown,
        newest,
        unmarked=tuple(each for each in unmarked if each not in unadoptable),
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
    return found if any(reads(each, kind) for each in brings) else None


# Derived from what the queue's cards are, which say these same requests, so
# a page drawing it again reads the answer with the page's others.
@derivation("automation.adopting_ends", reads=QUEUE_READS)
def _ends() -> tuple[tuple[str, str], ...]:
    """Each held run adopting the scan that waits ends, as its card says it and its page."""

    moved = {resource_key(key) for key in waiting_changes()}
    if not moved:
        return ()
    return tuple(
        (str(asked(held)), held_answer.request_url(held.id))
        for held in held_answer.pending(principal=internal_principal("playbooks"), limit=None)
        if held.resource_kind == OPERATION_KIND and held.resource_key in moved
    )


def standing(proposal: int | None = None) -> SourceStanding:
    """Where the automation source stands, with the proposal ``proposal``
    reviewed, or the newest one when none is named; RecordNotFound for a
    proposal it no longer holds."""

    found = automation_adoption.scan_result(proposal)
    if proposal is not None and found is None:
        raise RecordNotFound("No scan result has that ID.")
    asked = models.OperationRequest.objects.filter(resource__key=SOURCE_KEY, action=models.OperationRequest.Action.SCAN)
    scans = asked.select_related("resource", "lease").order_by("-created_at")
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
        procedures=tuple(operation_registry(catalog.digest).values()) if catalog else (),
    )


def adopted_revision() -> str:
    """The commit of the newest adoption, by the characters a page names it by; empty before any."""

    catalog = automation_adoption.adopted()
    return short_commit(catalog.revision) if catalog else ""


def entry_url(proposal: SourceProposal) -> str:
    """The audit entry that records what a scan read, which says what it
    changes and offers a person's decision on it; the scan's run page for
    one read before its rows were kept. Read once for every row that links it."""

    entries = AuditLog.objects.filter(
        object_type=audited_labels()[playbook_models.SourceProposal],
        object_id=str(proposal.pk),
        action=AuditLog.Action.CREATED,
    )
    entry = read_once(f"automation_sources.entry:{proposal.pk}", entries.values_list("pk", flat=True).first)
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
    plan = pending.plan
    adopts, rejects = _deciding(principal)
    shown: list[PageAction | None] = []
    if diff and principal.permits(Capability.READ_AUDIT_LOG):
        shown.append(pages.PageAction("View diff", entry_url(plan.proposal)))
    adoptable = not plan.unplaced and any(not change.problems for change in plan.changes)
    if adoptable and adopts:
        variant = automation_adoption.ADOPTABLE if plan.refused else "all"
        shown.append(pages.PageAction.of(Press(automation_adoption.ADOPT, str(plan.proposal.pk), variant=variant)))
    if rejects:
        shown.append(pages.PageAction.of(Press(automation_adoption.REJECT, str(plan.proposal.pk), variant="all")))
    return tuple(action for action in shown if action is not None)


def playbook_table(
    adopted: Collection[AdoptedProcedure], review: Reviewed | None, principal: Principal, *, every: bool = True
) -> DataTable:
    """The table of each playbook adopted (``every``) or only each one
    changed, and each one a waiting scan (``review``) adds, in the order of
    their titles: as adopted, or as the scan would bring it, and while the
    scan waits, how it changes each, with what ``principal`` may do about it."""

    changes = {change.key: change for change in review.plan.changes} if review is not None and review.pending else {}
    adopts, rejects = _deciding(principal)
    rows = [
        _row(procedure, changes.get(procedure.id), review, adopts=adopts, rejects=rejects, adopted=True, brief=every)
        for procedure in adopted
        if every or procedure.id in changes
    ]
    held = {procedure.id for procedure in adopted}
    rows.extend(
        _row(change.procedure, change, review, adopts=adopts, rejects=rejects, title=change.title, brief=every)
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
    procedure: AdoptedProcedure | None,
    change: PlaybookChange | None,
    review: Reviewed | None,
    *,
    adopts: bool,
    rejects: bool,
    adopted: bool = False,
    title: str = "",
    brief: bool = False,
) -> tuple[str, Row]:
    """One playbook's row by its title: ``procedure`` as adopted
    (``adopted``) or as the scan brings it, None for one HQ can't adopt,
    which is its ``title`` alone. Its adopted title links its command's
    page; one the scan brings has no page yet. Beneath its title a change HQ
    can't adopt says why, and, where the page says no more of the scan
    (``brief``), a waiting one the newest commits it lets run."""

    actions: list[PageAction | None] = []
    if change is not None and review is not None:
        sent = {"playbook": change.key}
        if adopts and not change.problems and not review.plan.unplaced:
            actions.append(
                pages.PageAction.of(Press(automation_adoption.ADOPT, str(review.plan.proposal.pk), sends=sent))
            )
        if rejects:
            actions.append(
                pages.PageAction.of(Press(automation_adoption.REJECT, str(review.plan.proposal.pk), sends=sent))
            )
    kind = change.change if change is not None else ""
    state = change_cell(kind)
    shown = tuple(filter(None, actions))
    data = {"change": kind} if kind else {}
    # Each reason HQ can't adopt it, under its name, where every width shows them.
    refused = tuple(Cell(problem) for problem in change.problems) if change is not None else ()
    waits = _newest(review, change.key) if brief and change is not None and review is not None else ()
    if procedure is None:
        # HQ kept nothing of it but its title and its problems, so they stand in for its facts.
        empty = Cell(blank=True)
        return title, Row((Cell(title, lines=refused), empty, empty, empty, state), actions=shown, data=data)
    url = command_url(capability_name(procedure.id)) if adopted else ""
    said = terms(procedure)
    return procedure.title, Row(
        (
            Cell(procedure.title, url, lines=(*refused, *waits)),
            Cell(said["effect"]),
            machines_cell(reachable(procedure)),
            Cell(said["access"]),
            state,
        ),
        actions=shown,
        data=data,
    )


# The most commits a playbook's row names, the rest counted on its scan's entry.
NAMED_COMMITS = 3


def _newest(review: Reviewed, key: str) -> tuple[Cell, ...]:
    """The newest commits adopting the change to the playbook ``key`` lets run, a line each."""

    carried = review.commits(key)
    found = [
        declared_link(subject, page) for each in carried.get(APPLIES, {}).values() for page, subject in each.items()
    ]
    named = map(Cell.of, found[:NAMED_COMMITS])
    rest = len(found) - NAMED_COMMITS
    more = (Cell(counted(rest, "more commit", "more commits"), entry_url(review.plan.proposal)),) if rest > 0 else ()
    return (*named, *more, *(Cell(str(dotted(UNKNOWN, why)), muted=True) for why in carried.get(UNKNOWN, {}).values()))


# ------------------------------------------------------- applying each head


# HQ's own ask for the previews of a new head.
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
    def manifest(self) -> AdoptedProcedure | None:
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
    def asked(self) -> Asked:
        """Its newest preview, the newest run that acted at its head since,
        each however asked, and the release that run went on to."""

        return _previews().get(self.record.key, (None, None, None))

    @cached_property
    def stands(self) -> tuple[Standing | None, ...]:
        """How its preview, its apply and its release stand, read once for every step."""

        found = iter(standings(each for each in self.asked if each is not None))
        return tuple(next(found) if each is not None else None for each in self.asked)

    @cached_property
    def release(self) -> Mapping[str, Any]:
        """What its apply goes on to release, {} for nothing: as its approval
        named it once applied, else as it stands now (``release_of``)."""

        if (apply := self.asked[1]) is not None:
            return handed(apply)
        return {} if not self.head or isinstance(self.told, InSync) else release_of(self.head)

    @cached_property
    def outdated(self) -> bool:
        """Whether its preview is no longer its playbook's (``outdated``)."""

        preview = self.asked[0]
        return preview is not None and outdated(preview.input or {})

    @cached_property
    def told(self) -> InSync | Changes | NotTold | None:
        """What its preview says would change, None until one of its playbook as adopted now passed."""

        preview, standing = self.asked[0], self.stands[0]
        if preview is None or standing is None or standing.state != DONE or self.outdated:
            return None
        return told(preview)

    @property
    def press(self) -> Press | None:
        """The press that applies its head: of its newest preview."""

        if (preview := self.asked[0]) is None:
            return None
        named = {"operation_id": str(preview.pk)}
        return Press(APPLY_PRESS, named, sends=named)


def _preview(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview = way.asked[0]
    if preview is None:
        return Read(Standing(IDLE))
    if way.outdated:
        return Read(Standing(IDLE, OUTDATED, url=run_url(str(preview.pk))))
    standing = way.stands[0] or Standing(IDLE)
    match way.told:
        case None:
            return Read(standing)
        case InSync():
            return Read(replace(standing, note="", word="In sync"))
        case Changes(said) | NotTold(said):
            return Read(replace(standing, note=said, word="Passed"))


def _approve(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview, apply, _release = way.asked
    if preview is None or way.told is None:
        return Read(Standing(IDLE))
    if isinstance(way.told, InSync):
        return Read(Standing(DONE, word="Nothing to approve", ended=preview.completed_at))
    if apply is not None:
        return Read(Standing(DONE, word="Approved", ended=apply.created_at))
    # Its preview's page shows what would change, or all it left, beside the press that applies it.
    return Read(Standing(IDLE, way.told.said, url=run_url(str(preview.pk))), yours=True)


def _apply(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    apply = way.stands[1]
    if apply is not None:
        return Read(apply)
    if way.stands[0] is None or not isinstance(way.told, InSync):
        return Read(Standing(IDLE))
    return Read(Standing(DONE, word="Nothing to apply", ended=way.stands[0].ended))


def _release(way: HeadWay) -> Read | None:
    if not way.release:
        return None
    apply = way.asked[1]
    stands = way.stands[2] or refusal(apply) or Standing(IDLE)
    if apply is not None and stands.state == FAILED and (since := released_since(apply, way.head)) is not None:
        (stands,) = standings((since,))
    return Read(stands)


def _carries(way: HeadWay) -> Carried | None:
    """What its reader weighs before they approve it: the release its apply
    goes on to, kept as approved once applied."""

    if way.asked[1] is not None:
        return None
    return Carried(weighed=tuple(Weighed.of(label, answer) for label, answer in release_said(way.release)))


def _about(way: HeadWay) -> str:
    """Its playbook's run as it stands now: a preview until that passed with
    something to apply, or not telling, then the run that applies it, asked
    for or yet to be."""

    applies = way.asked[1] is not None or isinstance(way.told, Changes | NotTold)
    operation = str((way.record.spec or {}).get("operation", ""))
    return run_title(operation, automation_adoption.playbook_titles(), check=bool(way.head) and not applies)


def _at(key: str, revision: str) -> str:
    return f"{key}@{revision}"


def head_flow(manifest: AdoptedProcedure, bound: Mapping[str, Any]) -> Flow | None:
    """The way a run of ``manifest`` bound as ``bound`` is a step of: its
    playbook's at the revision it runs, so each run of a playbook that
    previews each head stands on that head's way however it was asked, held
    or queued, and a newer one replaces a failed one; none for any other
    playbook. It hands on the release ``bound`` names (``release_of``)."""

    revision = (bound.get("parameters") or {}).get(REVISION)
    if not manifest.previews_head or not revision:
        return None
    release = bound.get("release") or {}
    hands = release and {**release, "commits": named_on(release["hosts"], str(revision))}
    return HEAD.flow(_at(resource_key(manifest.id), str(revision)), hands=hands)


def previewing(flow: Flow | None) -> None:
    """End the failed way ``flow``, the one a preview is about to be filed
    in, takes the place of: its playbook's at the head it last went to."""

    if flow is None:
        return
    preview, *_ = _previews().get(flow.key.rpartition("@")[0], (None,))
    if preview is not None and (way := preview.instance) is not None and way.key != flow.key:
        close_replaced(way)


# A head's newest preview, the run that applied it, and the release of its apps after that.
type Asked = tuple[OperationRequest | None, OperationRequest | None, OperationRequest | None]


@projected
def _previews() -> dict[str, tuple[OperationRequest, OperationRequest | None, OperationRequest | None]]:
    """The newest preview of each playbook at the head it last went to, the
    newest run of it that acted at that head since and the release of apps
    that run went on to, by its record's key: none of the heads before, and
    no apply that ended before it started, which changed nothing."""

    at_heads = OperationRequest.objects.filter(instance__workflow=HEAD.name, **{f"input__{CHECK}": True})
    # In that order the last of each playbook's is its newest.
    newest = dict(at_heads.order_by("instance__opened_at", "created_at").values_list("resource", "pk"))
    runs = OperationRequest.objects.select_related("resource", "approval", "instance")
    found = {each.instance_id: each for each in runs.filter(pk__in=newest.values())}
    acted = runs.filter(instance__in=found).exclude(input__has_key=CHECK).order_by("created_at")
    own = acted.filter(resource__in=[each.resource_id for each in found.values()])
    applies = {
        each.instance_id: each
        for each in own.exclude(NEVER_STARTED)
        if each.created_at > found[each.instance_id].created_at
    }
    # What follows an apply in its instance is the release: of another playbook, whether or not it started.
    after = acted.filter(instance__in=applies, action=OperationRequest.Action.RUN) if applies else ()
    releases = {
        each.instance_id: each
        for each in after
        if each.resource_id != found[each.instance_id].resource_id
        and each.created_at > applies[each.instance_id].created_at
    }
    return {each.resource.key: (each, applies.get(at), releases.get(at)) for at, each in found.items() if each.resource}


def replaced(preview: OperationRequest) -> bool:
    """Whether ``preview`` ran at a head and is not the one its playbook's way stands on."""

    flow, record = flow_of(preview), preview.resource
    if flow is None or flow.sequence != HEAD.name or record is None:
        return False
    return _previews()[record.key][0] != preview


def commits_applied(
    manifest: AdoptedProcedure, revision: str, hosts: Collection[str], *, in_sync: bool = False
) -> dict[str, dict[str, Any]]:
    """The commits applying ``manifest`` at ``revision`` on ``hosts`` brings
    or takes back since it last succeeded there, as an approval binds them, or,
    given ``in_sync``, since a preview last found nothing to change there."""

    ran = OperationRequest.objects.filter(
        resource__key=resource_key(manifest.id), state=OperationRequest.State.SUCCEEDED
    ).order_by("-created_at")
    settled = (
        run.input["parameters"]
        for run in (ran if in_sync else ran.exclude(input__has_key=CHECK))[:HISTORY_KEPT].iterator(chunk_size=10)
        if set(hosts) <= set(run.input["hosts"]) and (CHECK not in run.input or isinstance(told(run), InSync))
    )
    since = str(next(settled, dict[str, Any]()).get(REVISION, ""))
    return commits_between((since,), revision)


def commits_between(since: Iterable[str], revision: str) -> dict[str, dict[str, Any]]:
    """The commits of the source ``revision`` holds that each commit of
    ``since`` lacks, and the ones it lacks, in the shape
    ``app_releases.carried_by`` gives an app update's, each by its own short
    name; and why where HQ cannot tell."""

    found = automation_adoption.scan_result()
    held = repository_for(found.repository) if found is not None and found.repository else None
    at = short_commit(revision)
    if held is None or not any(revision == each["sha"] for each in held.history):
        return {UNKNOWN: {at: "HQ has not read the commit's history"}}
    carried: dict[str, dict[str, Any]] = {}
    for before in dict.fromkeys(since):
        if not any(before == each["sha"] for each in held.history):
            why = "Its last commit is older than the ones HQ read" if before else "HQ has read no apply of it"
            carried.setdefault(UNKNOWN, {})[at] = why
            continue
        for label, was, now in ((APPLIES, before, revision), (UNDOES, revision, before)):
            for each in commits_since(held, was, now):
                page = f"{held.url}/commit/{each['sha']}"
                carried.setdefault(label, {})[short_commit(each["sha"])] = {page: each.get("subject", "")}
    return carried


@projected
def ahead_of_setup(host: str) -> frozenset[str]:
    """The page of each commit a release on ``host`` applies that also changes
    what a playbook that previews each head sets up there, not applied there
    yet; none HQ cannot tell of, by its scans and the applies it reads back to."""

    head = source_head()
    released = {page for each in carries((host,), head).get(APPLIES, {}).values() for page in each}
    parents = {each["sha"]: each.get("parents") for held in repositories().values() for each in held.history}
    return frozenset(
        page
        for manifest in (operation_registry().values() if released else ())
        if manifest.previews_head and manifest.admits(MACHINE_KIND, host)
        for waits in commits_applied(manifest, head, (host,), in_sync=True).get(APPLIES, {}).values()
        for page in released & waits.keys()
        for sha in [page.rpartition("/")[2]]
        if (before := _objects(next(iter(parents[sha] or ()), ""))) and (after := _objects(sha))
        if _changes(manifest, before, after)
    )


def _previewed(key: str) -> tuple[str, str]:
    """The head the newest preview of the playbook whose record is ``key``
    ran at, and the playbook's revision it ran as; both "" before any."""

    preview, *_ = _previews().get(key, (None,))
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


def _changes(manifest: AdoptedProcedure, before: Mapping[str, str], after: Mapping[str, str]) -> bool:
    """Whether a path of ``manifest`` differs between two scans' files (``_objects``)."""

    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    return any(selects(manifest.paths, path) for path in changed)


def _due(manifest: AdoptedProcedure, head: str) -> bool:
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
    return before is None or _changes(manifest, before, after)


def preview_heads() -> None:
    """Queue, as HQ, a preview of each adopted playbook that previews each
    head, at the head of its repository's default branch, once for each head
    that changes one of its paths and each revision of the playbook it runs
    as. Called wherever one may have become due: a reading of the
    repositories or a scan is stored, or a playbook change is adopted or
    rejected. None of a playbook whose change waits for a person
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
        with hqs_own(PREVIEW_HEAD):
            queue_own(
                manifest,
                {**bound, "hosts": list(manifest.hosts), CHECK: True},
                principal=internal_principal("controller"),
                once=f"{manifest.id}:check:{head}:{manifest.revision}",
            )


WAITS = Finds(
    "head-change-waits",
    "Merged changes waiting to apply",
    remedy=Yours(
        Do("Read on its preview's page what would change, and apply it there.", label="Open preview"),
        "HQ applies a change to the machines only once you approve it.",
    ),
    clears="its apply runs, or a newer head previews with nothing to change",
    under_way="a merge to its branch changes the machines a playbook runs on once applied",
    failed="its preview, its apply or the release after it failed",
)

# HQ's sweep asks for it as it reads a new head (``preview_heads``), and a preview runs well inside this.
PREVIEW = StepSpec("Preview", _preview, HOST, waiting="Once HQ reads the new head", stalls_after=timedelta(hours=2))
APPROVE = StepSpec("Approve", _approve, PERSON, takes=APPLY_PRESS, finds=WAITS)
# Each of these two, once failed, is settled by a later run of its playbook, however asked, so its way stays open for one.
APPLY = StepSpec(
    "Apply", _apply, HOST, asked=APPLY_PRESS, then=Then(OperationRequest.Action.RUN, after_setup), retried=True
)
RELEASE = StepSpec("Release", _release, HOST, asked=APPLY, retried=True)

HEAD = SequenceSpec(
    "head_apply",
    (PREVIEW, APPROVE, APPLY, RELEASE),
    about=_about,
    record=OPERATION_KIND,
    subject=lambda filed: HeadWay(filed.record),
    # Its preview and its apply each ran at the head they name.
    stands_on=None,
    filed_as=lambda way: way.filed,
    press=lambda way: way.press,
    carries=_carries,
    # A head is applied once, by whichever command asked.
    needs=lambda way, _capability: way.asked[1] is None,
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
        # HQ's preview passed and what it stated never reached HQ, so what would change is not known: yours to decide.
        "untold": Example("head-untold", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # HQ's preview passed with changes, and an agent's apply of it, with the release after it, is held.
        "asked": Example("head-asked", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # HQ's preview passed with changes and ended, and the apply a person asked for from it runs.
        "applying": Example("head-applying", "automation-homelab-host_apply", APPLY, RUNNING, row="waiting"),
        # That apply done, and the release its approval named under way.
        "releasing": Example("head-releasing", "automation-homelab-host_apply", RELEASE, RUNNING, row="waiting"),
        # That release done, failed, and refused: its playbook adopted anew, a machine come to release an
        # app its approval did not name, or whoever asked barred from it, while the apply ran.
        "released": Example("head-released", "automation-homelab-host_apply", row="yours"),
        "release-failed": Example("head-release-failed", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"),
        "release-readopted": Example(
            "head-release-readopted", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"
        ),
        "release-unnamed": Example(
            "head-release-unnamed", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"
        ),
        "release-barred": Example("head-release-barred", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"),
        # That failed release's commits all applied since, by hand on each machine.
        "release-settled": Example("head-release-settled", "automation-homelab-host_apply", row="yours"),
        # That head applied again since the release failed: on its way again, that release no part of it.
        "release-reapplied": Example(
            "head-release-reapplied", "automation-homelab-host_apply", APPLY, RUNNING, row="waiting"
        ),
        # A refused release's head once a newer one is previewed: ended, still saying what was not released.
        "release-replaced": Example(
            "head-release-replaced",
            "automation-homelab-host_apply@e83be71a4999f9e658a268a714cb642b7b9cc871",
            RELEASE,
            FAILED,
            row="yours",
        ),
        # A head whose release holds an app HQ knows no release of: named for you as one it cannot tell of.
        "release-unread": Example(
            "head-release-unread", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"
        ),
        # That apply failed, so nothing is released.
        "failed": Example("head-apply-failed", "automation-homelab-host_apply", APPLY, FAILED, row="yours"),
    },
)
RULES = HEAD.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the playbooks domain declares."""

    return (HEAD,)
