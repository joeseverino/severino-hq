"""What the estate's derived facts read, declared once.

Every model a derivation queries is named here, so the topology, the findings
and the notifications agree on what a change to the estate is. A host table a
derivation reads without declaring is refused at that read under test. An installed
extension's tables cannot be named here: a derivation learns those the first
time it reads them and keys its answers on them from then on (``derivations``).
"""

import json
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from typing import Any

lazy from django.contrib.auth import get_user_model
lazy from django.db.models import Count, Max

lazy from hq.domains.control_plane.models import (
    UNENDED,
    OperationLease,
    OperationRequest,
    WorkflowInstance,
)
lazy from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND
lazy from hq.domains.control_plane.provider_adapters.caddy import CaddyAnswered

from .derivations import derivation
from .projection import iso
from .readings import HEARD, SITES_ANSWERED, Heard, judged, kept
lazy from . import agent_access, first_seen, github_estate, github_findings, reading_due
lazy from .answer_clock import reached
lazy from .automation_adoption import generation
lazy from .automation_heads import HEAD
lazy from .cadence import recently_used, silent_after
lazy from .dependency_updates import updated_by
lazy from .domains import composition
lazy from .github_estate import Repository
lazy from .held_answer import is_no_credential
lazy from .hq_self import listens_at
lazy from .reading_due import Row
lazy from .run_evidence import doing
lazy from .security import CLI_ACTOR, CLI_INTERFACE, Principal, agent_subject
lazy from .topology_facts import drifts

# The machines, and everything that ties to one (``machines.machine_catalog``).
_CATALOG_TABLES = (
    "control_plane.ManagedResource",
    "control_plane.ProviderInventory",
    "control_plane.ProviderConnection",
    # The adopted playbooks, whose logins a machine lets in or refuses.
    "control_plane.AdoptedCatalog",
)

# The estate: what is declared, what the controller observed, and the readings
# and registry records joined to them.
_ESTATE_TABLES = (
    *_CATALOG_TABLES,
    "control_plane.CapabilityRule",
    "control_plane.RefusedReport",
    "projects.Project",
    "analytics.AnalyticsSite",
    "analytics.RumDaily",
)


@dataclass(frozen=True, slots=True)
class Account:
    """What a derived answer reads of an account: whom a row names, and
    whether they may sign in. Never when they last did, which every sign-in
    writes."""

    pk: int
    username: str
    active: bool
    staff: bool
    superuser: bool


@derivation("people.accounts", reads=("auth.User",), compared=True)
def accounts() -> tuple[Account, ...]:
    """Every account as a derived answer names it (``history.who_did_each``)."""

    rows = get_user_model()._default_manager.order_by("pk")
    return tuple(
        Account(each.pk, each.get_username(), each.is_active, each.is_staff, each.is_superuser) for each in rows
    )


# The history every audited write adds to, read near each drift for what
# likely caused it, so its answer moves only when a change lands near one.
@derivation(
    "infrastructure.drift_near",
    reads=(
        "control_plane.ManagedResource",
        "control_plane.ProviderInventory",
        "control_plane.InboundFact",
        "core.AuditLog",
        accounts,
    ),
    compared=True,
)
def drift_near() -> tuple[tuple[str, datetime, tuple[tuple[str, datetime], ...]], ...]:
    """Each drifted declaration's key, when it was first seen drifting, and
    what else happened near then (``topology_facts.drifts``)."""

    return drifts()


# A repository's events tell of each run and job of every branch, and the map
# draws the checks of an update alone, so what it draws keys it, not their rows.
@derivation(
    "infrastructure.repositories_told",
    reads=("control_plane.InboundFact", "control_plane.ProviderInventory"),
    compared=True,
)
def repositories_told() -> tuple[str, ...]:
    """What the map draws of each repository, as read and told since: its
    head, its open updates and its deployments."""

    return tuple(
        json.dumps([each.name, each.head, *(on.model_dump_json() for on in (*each.update_pulls, *each.deployments))])
        for each in github_estate.repositories().values()
    )


@derivation(
    "infrastructure.repositories_judged",
    reads=("control_plane.InboundFact", "control_plane.ProviderInventory"),
    compared=True,
)
def repositories_judged() -> tuple[str, ...]:
    """What the findings, Notifications and the dashboard draw of each repository
    beside what the map does: what fails its default branch and why, the runs
    that wait on a reviewer, the run production's release came from, what
    updates its dependencies, and its last push."""

    return tuple(json.dumps(_judged(each)) for each in github_estate.repositories().values())


def _judged(repository: Repository) -> list[Any]:
    checks, release = repository.checks, repository.running_run
    return [
        repository.name,
        [(job, why.stored() if (why := checks.failures.get(job)) else None) for job in checks.failing],
        [(run.label, run.url) for run in repository.failing_runs],
        repository.waiting,
        release.model_dump_json(exclude={"jobs", "failures"}) if release else None,
        updated_by(False, repository),
        iso(repository.pushed_at),
    ]


# What a finding says of a worker's heartbeat, of a run asked and of when it
# was first seen moves less often than the rows each is read from, so each is
# a compared derivation whose answer, not those rows, keys the findings
# (``derivations.derivation``).
@derivation(HEARD, reads=("core.UpstreamReading",), compared=True)
def judgment() -> tuple[Heard, ...]:
    """Every heartbeat, its moment withheld until it is overdue, when this
    answer next changes with no write (``cadence.heard``)."""

    return tuple(each.withheld() for each in judged(silent_after))


# A run asked, claimed or finished moves the map only by the removals among them.
@derivation(
    "infrastructure.removals_pending",
    reads=("control_plane.OperationRequest", "control_plane.ManagedResource"),
    compared=True,
)
def removals_pending() -> tuple[str, ...]:
    """The key of each resource with a deletion queued or claimed."""

    removals = OperationRequest.objects.filter(action=OperationRequest.Action.DELETE, state__in=UNENDED)
    return tuple(removals.order_by("resource__key").values_list("resource__key", flat=True).distinct())


# A press on a certificate is offered by whether its renewal is under way.
@derivation(
    "infrastructure.renewals_pending",
    reads=("control_plane.OperationRequest", "control_plane.OperationLease"),
    compared=True,
)
def renewals_pending() -> tuple[tuple[str, str, bool], ...]:
    """Each certificate renewal queued or claimed, its state, and whether its claim's lease ran out."""

    renewals = OperationRequest.objects.filter(action=OperationRequest.Action.RENEW, state__in=UNENDED)
    return tuple(
        (str(each.pk), each.state, each.lease is not None and reached(each.lease.expires_at))
        for each in renewals.order_by("pk")
    )


# A site nothing else reads the health of stands as its server found it (``service_health``).
@derivation("infrastructure.sites_answered", reads=("core.UpstreamReading",), compared=True)
def sites_answered() -> tuple[tuple[str, datetime, bool, str], ...]:
    """Each site by its name, when its server last asked it through its
    Caddy, which each load ends with, whether it answered, and the address its name led to."""

    return tuple(
        (site.name, load.observed_at, site.answers or site.untrusted, site.address)
        for load in kept(SITES_ANSWERED)
        for site in CaddyAnswered.model_validate(load.value).sites
    )


# A worker's renewal moves its lease's end and its tasks so far, and neither moves an
# answer: one held to a lease's end reads it again there (``derivations.as_of``),
# and the tasks under way are said as the answer is read back (``work_runs.Doing``).
@derivation("runs.leased", reads=("control_plane.OperationLease",), compared=True)
def leased() -> tuple[tuple[int, bool, bool], ...]:
    """Each claim's lease, whether it ran out, and whether a task is under way."""

    leases = OperationLease.objects.order_by("pk").values_list("pk", "expires_at", "events")
    return tuple((pk, reached(ends), bool(doing(events))) for pk, ends, events in leases)


# A connection no probe reads stands as its event channel's heartbeat
# (``connections.lifecycle.Use``), so the estate is keyed on their judgment.
CATALOG_READS: tuple[str | Any, ...] = (*_CATALOG_TABLES, repositories_told, judgment)
ESTATE_READS: tuple[str | Any, ...] = (
    *_ESTATE_TABLES,
    repositories_told,
    drift_near,
    judgment,
    removals_pending,
    renewals_pending,
    sites_answered,
)


@dataclass(frozen=True, slots=True)
class Blocked:
    """Each blocked agent client by person, and each blocked device by client and node."""

    clients: tuple[tuple[str, str], ...]
    devices: tuple[tuple[str, str], ...]


# The agents' blocks, apart from when each was last seen, which every call writes.
@derivation("agents.blocked", reads=("core.AgentIdentity", "core.AgentDevice"), compared=True)
def blocked() -> Blocked:
    """Who a block holds now (``agent_access.held_askers``)."""

    return agent_access.blocks()


@derivation("infrastructure.reads_owed", reads=("control_plane.ReadingDue",), compared=True)
def owed() -> tuple[Row, ...]:
    """Every row a read somebody asked for by now is owed of, the oldest ask first."""

    return tuple(row for row in reading_due.asked() if row.asked_at and reached(row.asked_at))


@derivation("infrastructure.runs_asked", reads=(owed,), compared=True)
def runs_asked() -> tuple[tuple[str, datetime], ...]:
    """What each pending ask of the dependency update run names, oldest
    first, with when it was asked (``dependency_updates.asked_at``)."""

    return tuple((row.subject, row.asked_at) for row in owed() if row.kind == DEPENDENCY_RUN_KIND and row.asked_at)


@derivation("infrastructure.first_seen", reads=("core.UpstreamReading",), compared=True)
def first_seen_at() -> tuple[tuple[str, datetime], ...]:
    """When each open item of Notifications was first seen, by what it is about (``first_seen``)."""

    return tuple(sorted(first_seen.stored_dates().items()))


# Which of the attempts each App's delivery log holds HQ stored the event of,
# which moves far less often than the events stored.
@derivation(
    "infrastructure.delivered", reads=("control_plane.InboundEvent", "control_plane.ProviderInventory"), compared=True
)
def delivered() -> tuple[str, ...]:
    """The guids of the logged attempts HQ stored an event of (``github_findings.stored_deliveries``)."""

    return github_findings.stored_deliveries()


@derivation("infrastructure.heads_filed", reads=("control_plane.WorkflowInstance",), compared=True)
def heads_filed() -> tuple[int, int, datetime | None, datetime | None]:
    """What moves as a head's way (``automation_heads.HEAD``) opens or ends, and as no other workflow does."""

    ways = WorkflowInstance.objects.filter(workflow=HEAD.name)
    said = ways.aggregate(every=Count("pk"), ended=Count("ended_at"), last=Max("opened_at"), left=Max("ended_at"))
    return said["every"], said["ended"], said["last"], said["left"]


# The findings: the estate, the reads asked, the workers heard, and each
# record section a finding rule reads (``records.findings``).
FINDINGS_READS: tuple[str | Any, ...] = (
    *ESTATE_READS,
    # A run or job told of, which fails a branch before a read says so.
    repositories_judged,
    judgment,
    "control_plane.OperationRequest",
    leased,
    runs_asked,
    first_seen_at,
    delivered,
    # A held request is in Notifications and never on the map, so an ask derives no map again.
    "control_plane.ApprovalRequest",
    # The latest scan says which machines a playbook investigation can reach.
    "control_plane.SourceProposal",
    # Each time through a workflow, whose steps raise its findings.
    "control_plane.WorkflowInstance",
    heads_filed,
    # The releases kept, and the server errors each raised.
    "core.ReleaseSnapshot",
    "core.ServerError",
    # The machines each active run holds, which hold back a run asked there.
    "control_plane.OperationHost",
    # Who asked each run a workflow's step shows (``history.asked_by``), and
    # who the brakes hold back, whose asks wait: the pause and each block.
    accounts,
    # Whose merge of a head has HQ preview it.
    "core.LinkedAccount",
    "core.PersonRole",
    "core.AgentAccess",
    blocked,
    "assets.Asset",
    "calendars.Entry",
    "content.ContentItem",
    "content.ContentItem_related_documentation",
    "docs_index.DocumentationRecord",
    "expenses.Expense",
    "receipts.Receipt",
)

# The composed notifications: the findings, whose read set holds each held request's
# asker too (``history.asked_by``).
NOTIFICATION_READS: tuple[str | Any, ...] = FINDINGS_READS
# What says whether a new head is previewed, and why not (``automation_heads.judgments``).
HEAD_READS: tuple[str | Any, ...] = (
    *CATALOG_READS,
    "control_plane.SourceProposal",
    "control_plane.OperationRequest",
    leased,
    "control_plane.ApprovalRequest",
    heads_filed,
    accounts,
    "core.LinkedAccount",
    "core.PersonRole",
)
# What the setups that wait are read from (``automation_heads.setup_ahead``): of the workflows
# a head's alone (``heads_filed``), so work filed in any other derives none again.
SETUP_READS = tuple(each for each in NOTIFICATION_READS if each != "control_plane.WorkflowInstance")

# Notifications as one reader reads it (``notification_sources.readable_by``): the composed
# notifications, whether each held request's asker is paused or blocked, which
# decides whether it is offered for approval (``approvals.refusals``), and
# the person a credential signs in as (``security.person_of``).
READER_NOTIFICATION_READS: tuple[str | Any, ...] = (
    *NOTIFICATION_READS,
    "core.AgentIdentity",
    "core.AgentDevice",
    "core.LinkedAccount",
    # What a held edit of a record is read against to be offered
    # (``approvals.moved``): the records it links, beside the record itself.
    "assets.Asset_related_projects",
    "content.ContentItem_related_projects",
    "content.ContentItem_related_assets",
    "content.ContentItem_related_expenses",
    "docs_index.DocumentationRecord_related_projects",
    "docs_index.DocumentationRecord_related_assets",
    "docs_index.DocumentationRecord_related_expenses",
)

# What each person dismissed of it, and whose a mark is (``security.person_of``).
MARK_READS: tuple[str, ...] = ("core.DismissedNotification", "core.LinkedAccount", "core.PersonRole", "auth.User")


# The dashboard's cards and overviews: Notifications, whose items about HQ its own
# service carries in its health, each record domain's headline reading,
# which the findings read already, and the accounts linked to its reader.
DASHBOARD_READS: tuple[str | Any, ...] = (*NOTIFICATION_READS, "core.LinkedAccount")


def composed_variant() -> tuple[Any, ...]:
    """What a composition of every domain depends on besides rows and the clock.

    What the estate does, and which providers compose it.
    """

    return (*estate_variant(), composition())


def shared_reader(principal: Principal) -> Principal:
    """Who an answer that offers its reader nothing is derived for: the host's
    shell holding what ``principal`` holds, one for every person who holds the
    same. It is named for nobody, so it is told nothing they would not be. A
    credential is told only of what it asked for, so it is itself."""

    return Principal(CLI_ACTOR, CLI_INTERFACE, principal.held) if is_no_credential(principal) else principal


def estate_variant(principal: Principal | None = None) -> tuple[Any, ...]:
    """What an estate derivation depends on besides rows and the clock.

    Who is reading, since a projection is narrowed to what they may see; where
    this process serves HQ, which places HQ's own service; whether HQ is in
    use, which sets the sweep interval a finding quotes; and the catalog this
    process has read, which titles each playbook and says where it may run.
    """

    reader: tuple[Any, ...] = ()
    if principal is not None:
        reader = (
            agent_subject(principal),
            principal.interface,
            tuple(sorted(map(str, principal.held))),
        )
    return (*reader, *listens_at(), recently_used(), generation())


# A part of a page names the read set it is drawn from, and the live stream
# (``core.live``) asks for it again when one of the set's tables changes.
def _reads() -> dict[str, tuple[str, ...]]:
    return {
        "estate": _labels(ESTATE_READS),
        "notifications": _labels(READER_NOTIFICATION_READS),
        "dashboard": _labels(DASHBOARD_READS),
        "run": (
            "jobs.Job",
            "control_plane.OperationRequest",
            "control_plane.OperationLease",
            "control_plane.OperationHost",
            "control_plane.InboundFact",
            # A workflow of runs moves as a request in it is decided, and as it ends.
            "control_plane.ApprovalRequest",
            "control_plane.WorkflowInstance",
        ),
    }


def _labels(read_set: tuple[str | Any, ...]) -> tuple[str, ...]:
    """The models a read set reads, those of each derivation it names
    included, so a part drawn from it is drawn again when any is written."""

    named = [label for each in read_set if not isinstance(each, str) for label in each.derivation.reads]
    return tuple(dict.fromkeys((*(each for each in read_set if isinstance(each, str)), *named)))


@cache
def reads() -> dict[str, tuple[str, ...]]:
    """What each part of a page can be drawn from, by the name it declares: model labels."""

    return _reads()


def region(name: str, drawn: bool = True) -> dict[str, str]:
    """The ``data-`` hooks of a part of a page drawn from the read set
    ``name`` while ``drawn``: a region of its page, asked for again when a
    change to it commits; none once the server stops drawing them."""

    if name not in reads():
        raise ValueError(f"{name!r} is no read set: {', '.join(reads())}.")
    return {"fragment": "", "fragment-live": name} if drawn else {}
