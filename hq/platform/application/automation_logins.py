"""Whether each machine lets in the login a playbook plays as there, known before a run needs it.

Which logins are tried is derived from the adopted playbooks alone: each plays
as its privilege's profile (``playbook_reach.login_profile``) on every machine
it is written for and every one it delegates tasks to, where the worker has a
login (``playbook_reach.logins``). HQ asks each profile's worker to try them as
they come due (``next_try``) and as a run that changes a machine ends, as a try
asked on one of that profile's playbook records, so the claim reaches the
worker lent that profile's keys and no other. The worker offers each login's
key alone, opens no session and closes the connection (hq_runner/logins.py), so
nothing runs on the machine, it holds no key beyond the ones its runs use, and
a refused key is tried once a clock's turn, never in a loop that would trip a
host's ban on failed logins.

The probe lives in the worker because the worker alone holds these keys: no
controller pass is lent a runner transport's identity (``Pass.lends`` in
controller/host/controller.go), and that is not to change.

What it found is the ``automation.login`` reading, kept per machine and
profile. A refused login is a finding on its machine, refuses a run there
before it starts (``playbook_reach.reached``), and is the connection to that
machine refused (``connections.lifecycle``).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, TypedDict

from django.db.models import Max
from django.utils import timezone
from django.utils.text import get_text_list

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.automation import LOGIN_KIND, REACHED, REFUSED, AutomationLoginRecord
from hq.domains.control_plane.observations.host import HostRenderStatusRecord
from hq.domains.jobs.models import Job, JobState
from hq.platform.application.json_schemas import MESSAGE, Int64
lazy from hq.domains.control_plane.observations import OBSERVATIONS

from .findings.model import Finding, FindingEstate, FindingRule, Level, matter_key
from .findings.steps import Do, Yours
from .labels import dotted
from .projection import projected
from .reading_facts import OnEachMachine, ReadingRow
from .record_errors import worded
from .security import Principal
from .tone import Tone
from .ui import ended
lazy from .automation_adoption import operation_registry, playbook_titles
lazy from .automation_runs import CHECK, manifest_of, run_profile
lazy from .automation_verdict import adopted_record
lazy from .cadence import ask, automation_standing
lazy from .facts import records_of
lazy from .inventory import keep
lazy from .playbook_reach import login_profile, logins
lazy from .resource_operations import asked_fields, enqueue

if TYPE_CHECKING:
    from .refusal_pointers import RefusedLogin

# HQ's own work that asks each profile's worker to try its logins.
TRY = "automation.logins"
RULE = "login-refused"
# How long after a try the next is while a login is yet to be let in: a key
# authorized since shows within the hour, and one refused try an hour never
# trips a host's ban on failed logins.
UNTIL_LET_IN = timedelta(hours=1)
# The longest a run asked before a try waits its turn and still ends since it.
WAITED = timedelta(days=1)
# Why a run is refused before it starts while a machine it logs in to refuses its login.
LOGIN_REFUSED = worded("A machine this runs on refuses the login it plays as. Authorize its key there first.")


@MESSAGE
class LoginsInput(TypedDict):
    """What a claimed try of the logins binds to, as it was asked for."""

    generation: Int64
    """The generation of the playbook record it was asked on, which its report names."""
    hosts: list[str]
    """The machines whose logins it tries, by the names the worker's logins name them."""


@projected
def plays() -> dict[str, dict[str, tuple[str, ...]]]:
    """Each profile the adopted playbooks play as, to each machine they log
    in to as it, by the name the worker's login names it, to the ids of the
    playbooks that do, each A to Z."""

    found: dict[str, dict[str, set[str]]] = {}
    for manifest in operation_registry().values():
        for machine in logins(manifest):
            found.setdefault(login_profile(manifest), {}).setdefault(machine, set()).add(manifest.id)
    return {
        profile: {machine: tuple(sorted(ids)) for machine, ids in sorted(machines.items())}
        for profile, machines in sorted(found.items())
    }


def next_try() -> datetime:
    """When the logins are next tried: on the reading's own clock while every
    machine lets each in, ``UNTIL_LET_IN`` after the last try until then, and
    at once where the connections that lend them were rendered, or a run that
    changes a machine ended, since it."""

    now = timezone.now()
    tried = Job.objects.filter(kind=TRY, state=JobState.SUCCEEDED).aggregate(at=Max("created_at"))["at"]
    if tried is None:
        return now
    successes = (each.status.last_success for each in records_of(HostRenderStatusRecord) if each.status)
    if any(each and each.rendered_at and each.rendered_at > tried for each in successes):
        return now
    # By when each was asked, as the table is indexed: one that waited longer than that for its turn is met by
    # the reading's own clock.
    ran = OperationRequest.objects.filter(
        action=OperationRequest.Action.RUN,
        created_at__gt=tried - WAITED,
        claimed_at__isnull=False,
        completed_at__gt=tried,
    )
    if any(
        (playbook := manifest_of(asked)) is not None and playbook.effect.changes and not asked.get(CHECK)
        for asked in ran.values_list("input", flat=True)
    ):
        return now
    if (soon := tried + UNTIL_LET_IN) > now:
        return soon
    let_in = {(each.profile, each.machine) for each in records_of(AutomationLoginRecord) if each.outcome == REACHED}
    needed = {(profile, machine) for profile, machines in plays().items() for machine in machines}
    return tried + (OBSERVATIONS[LOGIN_KIND].every or UNTIL_LET_IN) if needed <= let_in else soon


def ask_logins(principal: Principal, *, asked_in: str) -> dict[str, Any]:
    """Ask each profile's worker to try the logins its playbooks play as,
    where one reports and none is asked already; what was asked, by profile.

    Each try is queued once for ``asked_in``, the job that asks, so a job
    that runs its work again files no second try of a profile's logins.
    """

    asked: dict[str, list[str]] = {}
    by_profile = {
        login_profile(manifest): manifest for manifest in sorted(operation_registry().values(), key=lambda m: m.id)
    }
    for profile, machines in plays().items():
        if automation_standing(profile).cannot("try its logins"):
            continue
        hosts = list(machines)
        _operation, created = enqueue(
            OperationRequest.Action.TRY_LOGINS,
            partial(_try, principal, by_profile[profile], hosts),
            once=f"{TRY}:{profile}:{asked_in}",
        )
        if created:
            asked[profile] = hosts
    if asked:
        # The worker pulls each try over the bridge; the ring only says one waits.
        ask(doorbell="automation")
    return {"asked": asked}


def _try(principal: Principal, manifest: Any, hosts: list[str]) -> Any:
    """The playbook record a try of ``hosts``' logins is asked on, and what it asks."""

    resource = adopted_record(manifest)
    return resource, asked_fields(principal, reason="", **LoginsInput(generation=resource.generation, hosts=hosts))


def record_logins(operation: OperationRequest, records: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep what a try of the logins found, each login's record replacing its
    last; what it found as its run's result says it: the login, by its account
    else its profile, how many machines let it in, and whether any answered
    other than at its last try.

    Refused unless each is a login of the profile the try was asked of, to a
    machine it named: a worker misstates only the logins it was asked to try.
    """

    profile = run_profile(operation)
    named = set((operation.input or {}).get("hosts") or ())
    if any(record.get("profile") != profile or record.get("machine") not in named for record in records):
        raise ValueError("A try of the logins reports only the logins it was asked to try.")
    now = timezone.now()
    before = {(held.machine, held.profile): held.outcome for held in records_of(AutomationLoginRecord)}
    changed = any(before.get((record["machine"], profile)) != record.get("outcome") for record in records)
    for record in records:
        keep(LOGIN_KIND, ("machine", "profile"), record, read_at=now)
    accounts = sorted({str(record.get("user") or profile) for record in records}) or [profile]
    let_in = sum(record.get("outcome") == REACHED for record in records)
    said = dotted(get_text_list(accounts, "and"), f"{let_in} of {len(records)} let in")
    return {"message": str(said), "changed": changed}


@dataclass(frozen=True, slots=True)
class LoginRow(ReadingRow):
    """One login as the worker found it, about the machine it logs in to."""

    KIND = LOGIN_KIND

    machine: str = ""
    profile: str = ""
    outcome: str = ""
    user: str = ""
    key: str = ""
    said: str = ""

    @property
    def through(self) -> str:
        return self.machine

    @property
    def login(self) -> str:
        """The login as a person names it: its account, else its profile."""

        return self.user or self.profile

    @property
    def blocks(self) -> tuple[str, ...]:
        """The adopted playbooks that log in to its machine as it, by title."""

        titles = playbook_titles()
        found = plays().get(self.profile, {}).get(self.machine, ())
        return tuple(sorted((titles.get(each, each) for each in found), key=str.casefold))

    @property
    def refused(self) -> bool:
        """Whether its machine refused it, while a playbook still plays as it there."""

        return self.outcome == REFUSED and bool(self.blocks)


@projected
def _refusals() -> dict[tuple[str, str], LoginRow]:
    """Each login a machine refused, by its profile and the machine's name as the worker's login names it."""

    rows = (LoginRow.record(record, None) for record in records_of(AutomationLoginRecord))
    return {(row.profile, row.machine): row for row in rows if row.refused}


def refused_logins(profile: str) -> Mapping[str, LoginRow]:
    """Each machine, by the name the worker's login names it, that refused
    ``profile``'s login when the worker last tried it."""

    return {machine: row for (held, machine), row in _refusals().items() if held == profile}


def refusing_machines() -> frozenset[str]:
    """Each machine, by the name the worker's login names it, that refused
    the login of a profile an adopted playbook plays as.

    Read from the records and the manifests alone, never ``plays``, which
    places machines through the catalog, and the catalog reads how each
    connection stands, which reads this.
    """

    profiles = {login_profile(manifest) for manifest in operation_registry().values()}
    return frozenset(
        login.machine
        for login in records_of(AutomationLoginRecord)
        if login.outcome == REFUSED and login.profile in profiles
    )


def _refuses(rows: tuple[LoginRow, ...]) -> str:
    """What a machine does to the logins it refused, in the words its finding claims."""

    if len(rows) == 1:
        return f"Refuses the {rows[0].login} login"
    return f"Refuses the {get_text_list([row.login for row in rows], 'and')} logins"


def refused_details(rows: tuple[LoginRow, ...]) -> list[RefusedLogin]:
    """Each refused login a run needs, as a refusal's details name it."""

    return [{"machine": row.machine, "login": row.login, "said": row.said} for row in rows]


def _blocked(rows: tuple[LoginRow, ...]) -> str:
    titles = sorted({title for row in rows for title in row.blocks})
    return ended(f"Blocks {get_text_list(titles, 'and')}")


def _evidence(row: LoginRow) -> tuple[tuple[str, str], ...]:
    return (
        ("Login", f"{row.login} ({row.profile})" if row.user else row.profile),
        ("Blocks", ", ".join(row.blocks)),
        *((("Said", row.said),) if row.said else ()),
    )


def _fixes(node: Any, row: LoginRow) -> tuple[Do, ...]:
    if not row.key:
        return (Do(ended(f"Authorize the {row.login} login's key on {node.label}"), label="Authorize login key"),)
    return (
        Do(
            ended(f"Add this line to {row.login}'s ~/.ssh/authorized_keys on {node.label}"),
            value=row.key,
            label="Add login key",
        ),
    )


_refused = OnEachMachine(
    row=LoginRow,
    picked=lambda row: row.refused,
    claim=_refuses,
    gist=_blocked,
    evidence=_evidence,
    fixes=_fixes,
)


def refused_there(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of each machine the connection ``finding`` is about reaches
    that refuses a playbook's login, by its key, which is why the connection
    stands refused (``connections.lifecycle``)."""

    return tuple(
        matter_key(RULE, edge.target)
        for edge in estate.topology.edges
        if edge.kind == "reaches" and edge.source == finding.subject
    )


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        RULE,
        "Login refused",
        (Level(Tone.SERIOUS, "a machine refuses the key of a login a playbook runs as"),),
        _refused,
        gathered=True,
        remedy=Yours(
            Do("Authorize the login's key on the machine.", label="Authorize login key"),
            "HQ cannot authorize a key on a machine that refuses its login.",
        ),
    ),
)
