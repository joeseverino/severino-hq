"""Asking HQ's runner which playbooks its repository declares whenever that
repository's default branch moves, and storing what it found as a scan result.

Nothing is fetched here: the worker reads the repository with the token only it
holds and reports over the bridge. A proposal is never adopted and never
runnable. How the scan reads a repository: docs/Architecture.md, "Scanning
the playbooks".
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane import models, playbook_models
lazy from hq.domains.control_plane.provider_adapters.automation import SOURCE_KIND
lazy from hq.platform.core.attribution import hqs_own
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.models import AuditLog

from .asks import Standing
from .derivations import derivation
from .derived_inputs import NOTIFICATION_READS
from .labels import dotted, short_commit
from .linked import Linked
from .page_body import Notice
from .projection import projected, read_once
from .security import Capability, Principal, internal_principal
from .titled import Titled
lazy from . import asks, automation_adoption, held_answer, pages
lazy from .action_links import Press, offer
lazy from .app_releases import APPLIES, CARRIED, UNDOES, UNKNOWN, commits_since
lazy from .approval_review import asked, change_cell, grouped, marked
lazy from .automation_adoption import operation_registry
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
    READ_PROFILE,
    capability_name,
    reads,
    resource_key,
)
lazy from .automation_workers import machines_cell
lazy from .cadence import ask, automation_standing
lazy from .command_routes import command_url
lazy from .entity_links import declared_link
lazy from .github_estate import Repository, repository_for
lazy from .github_public import repository_key
lazy from .infrastructure import ManagedResourceCommand, save_sourced
lazy from .moments import today
lazy from .pages import told_now
lazy from .playbook_about import machines_set_up, terms
lazy from .record_errors import RecordNotFound
lazy from .resource_operations import Prepared, asked_fields, enqueue
lazy from .routes import reverse
lazy from .tables import Cell, DataTable, Field as Column, Row
lazy from .ui import counted
lazy from .web_addresses import commit_page
lazy from .work_runs import run_url, standings

if TYPE_CHECKING:
    from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal

    from .approval_review import ChangePreview
    from .automation_adoption import AdoptionPlan, PlaybookChange
    from .pages import PageAction

# HQ's own act of asking for a scan, as its audit rows name it.
SCAN = Titled("automation.source.scan", "Requested a scan of the playbooks")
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


def _repository(newest: SourceProposal | None) -> Repository | None:
    return repository_for(newest.repository) if newest is not None and newest.repository else None


def source_repository() -> Repository | None:
    """The playbooks' repository as HQ last read it; None while no scan
    result names it, or HQ has not read it."""

    return _repository(automation_adoption.scan_result())


def _head(newest: SourceProposal | None) -> str:
    """The head of the default branch of the repository ``newest`` names, as
    HQ last read it; "" for none."""

    found = _repository(newest)
    return found.head.get("sha", "") if found is not None else ""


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

    Asked as a reading of the repositories is stored, which a push to the
    repository makes due, and as a scan ends (``scan_ended``), so a push is
    scanned with nobody asking.
    """

    head = _moved_past(automation_adoption.scan_result())
    if head is None:
        return None
    return queue_scan(principal=principal, once=_once(head))


def _once(head: str) -> str:
    return f"scan:{head or 'unnamed'}:{today()}"


def scan_pushed(repository: str, commit: str) -> None:
    """Scan the source as HQ hears its branch moved to ``commit``, before the
    repository is read again. A merge HQ is making queues what follows it
    first, since the one worker takes a scan and a run in turn; the reading
    asks for its scan (``scan_when_due``)."""

    newest = automation_adoption.scan_result()
    if newest is None or newest.repository != repository or newest.revision == commit:
        return
    merging = OperationRequest.objects.filter(
        action=OperationRequest.Action.MERGE, state=OperationRequest.State.CLAIMED
    )
    if not merging.exists():
        with hqs_own(SCAN):
            queue_scan(principal=internal_principal("controller"), once=_once(commit))


def source_renamed(was: str, now: str) -> None:
    """Follow the source to the name ``now`` where it is the repository named
    ``was``, so a move of its branch is still known as this source's."""

    newest = automation_adoption.scan_result()
    if newest is not None and repository_key(newest.repository) == repository_key(was):
        newest.repository = now
        newest.save()


def scan_ended(ended: OperationRequest) -> None:
    """Scan the source again as a scan of it ``ended``, where a push came
    while it was claimed: the scan under way answered that push's ask, and
    may have read the commit before it. One called off is not asked again."""

    newest = automation_adoption.scan_result() if ended.action == OperationRequest.Action.SCAN else None
    if newest is not None and ended.state != OperationRequest.State.CANCELLED:
        scan_pushed(newest.repository, _head(newest) or newest.revision)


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
    """Where the automation source stands: how its newest scan went,
    the newest proposal reviewed, and the catalog adopted now."""

    # How the newest scan that ended went: whether HQ's worker reached the
    # repository. Before any has, how the first one stands.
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


# Derived from what the notification cards are, which say these same requests, so
# a page drawing it again reads the answer with the page's others.
@derivation("automation.adopting_ends", reads=NOTIFICATION_READS)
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


def scanning() -> models.OperationRequest | None:
    """The scan of the source that is queued or under way, None for none."""

    found = models.OperationRequest.objects.filter(action=models.OperationRequest.Action.SCAN, state__in=UNENDED)
    return found.select_related("resource").first()


def being_scanned(head: str) -> bool:
    """Whether ``head`` is the source's, and its scan is still to say what it changes."""

    return bool(head) and head == _moved_past(automation_adoption.scan_result()) and scanning() is not None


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
    reached = scan
    if scan is not None and scan.state in UNENDED:
        reached = scans.exclude(state__in=UNENDED).first() or scan
    catalog = automation_adoption.adopted()
    return SourceStanding(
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
    scan = {"proposal": str(plan.proposal.pk)}
    adopts, rejects = _deciding(principal)
    shown: list[PageAction | None] = []
    if diff and principal.permits(Capability.READ_AUDIT_LOG):
        shown.append(pages.PageAction("View diff", entry_url(plan.proposal)))
    adoptable = not plan.unplaced and any(not change.problems for change in plan.changes)
    if adoptable and adopts:
        variant = automation_adoption.ADOPTABLE if plan.refused else "all"
        shown.append(pages.PageAction.of(Press(automation_adoption.ADOPT, scan, variant=variant)))
    if rejects:
        shown.append(pages.PageAction.of(Press(automation_adoption.REJECT, scan, variant="all")))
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
        Column("Machines", drop=1),
        Column("Access", drop=2),
        *((Column("Status", kind="status"),) if deciding else ()),
    )
    shown = sorted(rows, key=lambda row: row[0].casefold())
    return DataTable(
        "Playbooks",
        columns,
        tuple(replace(row, cells=row.cells[: len(columns)]) for _title, row in shown),
        region={"empty": "No playbooks are adopted yet." if every else "This scan changes no playbook."},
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
        sent, scan = {"playbook": change.key}, {"proposal": str(review.plan.proposal.pk)}
        if adopts and not change.problems and not review.plan.unplaced:
            actions.append(pages.PageAction.of(Press(automation_adoption.ADOPT, scan, sends=sent)))
        if rejects:
            actions.append(pages.PageAction.of(Press(automation_adoption.REJECT, scan, sends=sent)))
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
            machines_cell(machines_set_up(procedure)),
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
    return (
        *named,
        *more,
        *(Cell(str(dotted(CARRIED[UNKNOWN], why)), muted=True) for why in carried.get(UNKNOWN, {}).values()),
    )


def subject_of(revision: str) -> str:
    """The subject of the source's commit ``revision``; "" where the history HQ read does not hold it."""

    found = automation_adoption.scan_result()
    held = repository_for(found.repository) if found is not None and found.repository else None
    subjects = (each.get("subject", "") for each in held.history if each["sha"] == revision) if held else ()
    return str(next(iter(subjects), ""))


def holds(revision: str, commit: str) -> bool:
    """Whether ``revision`` of the source holds ``commit``, as far as HQ read back."""

    return revision == commit or not commits_between((commit,), revision).keys() & {UNDOES, UNKNOWN}


def commits_between(since: Iterable[str], revision: str) -> dict[str, dict[str, Any]]:
    """The commits of the source ``revision`` holds that each commit of
    ``since`` lacks, and the ones it lacks, in the shape
    ``app_releases.carried_by`` gives an app update's, each by its own short
    name; and why where HQ cannot tell."""

    found = automation_adoption.scan_result()
    held = repository_for(found.repository) if found is not None and found.repository else None
    at = short_commit(revision)
    if held is None or not any(revision == each["sha"] for each in held.history):
        return {UNKNOWN: {at: "Commit history not read"}}
    carried: dict[str, dict[str, Any]] = {}
    for before in dict.fromkeys(since):
        if not any(before == each["sha"] for each in held.history):
            why = "Last applied commit is too old to compare" if before else "First apply here"
            carried.setdefault(UNKNOWN, {})[at] = why
            continue
        for label, was, now in ((APPLIES, before, revision), (UNDOES, revision, before)):
            for each in commits_since(held, was, now):
                page = commit_page(held.url, each["sha"])
                carried.setdefault(label, {})[short_commit(each["sha"])] = {page: each.get("subject", "")}
    return carried
