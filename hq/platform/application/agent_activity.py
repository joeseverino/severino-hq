"""Each agent HQ has seen, as the Agents page shows it: grant, devices, recent activity and open listen streams.

One windowed query over the indexed audit columns reads every agent's events,
so the page costs the same however long the log.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial

from django.conf import settings
from django.db.models import Aggregate, Case, CharField, Count, F, IntegerField, Max, Min, Q, Sum, Value, When, Window
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, RowNumber
from django.utils import timezone

from hq.platform.application.role_choices import Role
from hq.platform.core.audit import audited_labels
from hq.platform.core.models import AgentDevice, AgentIdentity, AuditLog, LinkedAccount

from . import agent_devices, agent_limits, denials, roles
from .agent_access import (
    GrantStanding,
    agent_label,
    agent_name,
    app_clients,
    client_names,
    client_page,
    client_read,
    drawn_api,
    grant_standing,
    machine_clients,
    machine_grant,
    machine_grantable,
    person_clients,
)
from .agent_devices import DeviceStanding
from .agent_registry import identities
from .linked_accounts import tailnet_agreement_of
from .refusal_codes import LATER_CODES, Code
from .security import (
    Capability,
    agent_grant,
    agent_grantable,
    subject_of,
    web_principal,
)
from .tone import Tone, Toned
lazy from .pages import reads_page

# How far back the page reads, and how many of an agent's latest events it shows.
RECENT = timedelta(days=7)
SHOWN = 5

# How a provider's permission list is written from HQ's catalog, which the
# page's steps for adding an agent and a missing permission's fix point at.
CLIENT_SETUP = ("API.md", "setting-up-a-client")

DENIED = Q(action=AuditLog.Action.DENIED)

# Whose events: a client, and the person it acted for by key, None where an event names none.
type Whose = tuple[str, int | None]


@dataclass(frozen=True, slots=True)
class Activity:
    """What an agent, or one of its devices, did over the window: its latest
    events, newest first, and the counts of all of them (``_tally``).

    A read records no event, so it is in none of the counts: the last seen
    beside them is what says an agent called.
    """

    latest: tuple[AuditLog, ...] = ()
    changes: int = 0
    refused: int = 0
    limited: int = 0


@dataclass(frozen=True, slots=True)
class DeviceRow:
    """One device an agent called from, as its row on the Agents page shows it.

    A device HQ has a record of (``record``) stands as that record says. A call
    no tailnet device sent has none, so nothing can be approved: it is
    ``UNPLACEABLE``, named by the ``address`` it was refused from, with the
    code it was refused with (``refusal``).
    """

    standing: DeviceStanding
    name: str
    first_seen: datetime | None
    last_seen: datetime | None
    activity: Activity = Activity()
    os: str = ""
    owner: str = ""
    record: AgentDevice | None = None
    address: str = ""
    refusal: Code | None = None
    # Whether the person reading may approve it: theirs, or a machine's.
    yours: bool = False
    # Whether its tailnet owner is the person its calls are for
    # (``linked_accounts.tailnet_agreement``).
    owned_by_person: bool = False

    @property
    def waits_for(self) -> str:
        """Whom an approval waits on, when it is not the reader."""

        record = self.record
        if self.standing is not DeviceStanding.AWAITING or self.yours or record is None or record.person is None:
            return ""
        return record.person.get_username()

    @property
    def anchor(self) -> str:
        """The row's id on the page, which a refusal from the device points at."""

        if self.record is not None:
            return agent_devices.device_anchor(self.record.pk)
        return agent_devices.device_anchor(f"unplaced-{self.address.replace(':', '-').replace('.', '-')}")


@dataclass(frozen=True, slots=True)
class DevicePrompt:
    """A device awaiting the approval of the person reading: what it asks, and the row it is on."""

    agent: str
    device: DeviceRow
    record: AgentDevice

    @property
    def text(self) -> str:
        return agent_devices.wants_to_act(self.agent, self.record)


@dataclass(frozen=True, slots=True)
class Watched:
    """One resource an open stream watches, and when it last changed, None before it has."""

    resource: str
    changed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Streams:
    """The listen streams an agent holds open now, against how many it may,
    and each resource they watch.

    Held by this process's limits, which hold every stream, since HQ serves
    from one process.
    """

    open: int = 0
    cap: int = 0
    watching: tuple[Watched, ...] = ()

    @classmethod
    def of(cls, subject: str) -> Streams:
        held = agent_limits.limits().streams(subject)
        watching = tuple(Watched(resource, slot.last_changed(resource)) for slot in held for resource in slot.watching)
        return cls(len(held), settings.SEVERINO_AGENT_STREAMS_AT_ONCE, watching)

    @property
    def full(self) -> bool:
        """Every one it may hold is open, so its next is refused ``too_many_calls``."""

        return bool(self.cap) and self.open >= self.cap


class Admission(Toned):
    """Whether an agent's tokens are let in now, and if not, what stops them,
    as its row on the Agents page says it."""

    ALLOWED = "Allowed", Tone.GOOD
    # HQ declared its grant and Pocket ID does not hold it yet.
    GRANTING = "Granting", Tone.NEUTRAL
    # Granted, and its last token carried nothing HQ uses.
    SIGN_IN_AGAIN = "Sign in again", Tone.ATTENTION
    NOT_GRANTED = "Not granted", Tone.ATTENTION
    # Granted by HQ, and its client is gone from Pocket ID.
    UNREGISTERED = "Not in Pocket ID", Tone.ATTENTION
    # Granted, and its first call has not come.
    READY = "Ready", Tone.NEUTRAL
    # Granted, and refused from every device it called from.
    DEVICE_WAITS = "Needs approval", Tone.ATTENTION
    DEVICE_BLOCKED = "Device blocked", Tone.SERIOUS
    NO_ROLE = "No role", Tone.ATTENTION
    BLOCKED = "Blocked", Tone.SERIOUS


@dataclass(frozen=True, slots=True)
class AgentStanding:
    """One agent: who it is and acts for, what of its grant is in force here, and what it did lately.

    ``activity`` is what its client did for its person over the window. An
    event that names no person is the client's own, never a person's.
    """

    identity: AgentIdentity
    in_force: tuple[str, ...]
    activity: Activity
    # The unit HQ answers for (``security.agent_subject``): what a block names.
    subject: str = ""
    # What a person reads it as (``agent_name``), and the row as they read it:
    # that, and the person it acts for.
    name: str = ""
    label: str = ""
    # Granted, but beyond what its person's role holds.
    beyond_role: tuple[str, ...] = ()
    # What HQ offers an agent within its person's role that their last sign-in
    # did not carry: what a refusal names as ``insufficient_scope``, and what a
    # sign-in that asks for every permission is refused for until the identity
    # provider grants it. None for a machine's own token, which asks only for
    # what its automation needs.
    missing: tuple[str, ...] = ()
    # Its person's role ("" for none) and when their last sign-in confirmed it;
    # both empty for a machine's own token, which acts for nobody.
    role: str = ""
    role_confirmed: datetime | None = None
    devices: tuple[DeviceRow, ...] = ()
    streams: Streams = Streams()
    # Whether HQ grants its client what its token asks for (``grant_standing``).
    grant: GrantStanding = ""
    # Its client's page in Pocket ID, "" where HQ last read none there.
    page: str = ""
    # For one that signs in as itself: whether it does so with a secret, and
    # what Pocket ID holds for it that HQ does not declare.
    secret: bool = False
    undeclared: tuple[str, ...] = ()
    # Its client is granted for the people who sign in through it, and none has called through it yet.
    for_people: bool = False

    @property
    def admission(self) -> Admission:
        """Whether its tokens are let in now: a block or its person's missing
        role first, then its grant, then the devices it calls from, then
        what its last token carried."""

        if self.identity.blocked_at:
            return Admission.BLOCKED
        if self.acts_for_nobody:
            return Admission.NO_ROLE
        if self.grant == "none" or (not self.grant and not self.in_force):
            return Admission.NOT_GRANTED
        if self.grant == "absent":
            return Admission.UNREGISTERED
        if self.grant == "granting":
            return Admission.GRANTING
        placed = {device.standing for device in self.devices if device.record is not None}
        if placed and DeviceStanding.APPROVED not in placed:
            return Admission.DEVICE_WAITS if DeviceStanding.AWAITING in placed else Admission.DEVICE_BLOCKED
        if not self.called:
            return Admission.READY
        return Admission.ALLOWED if self.in_force else Admission.SIGN_IN_AGAIN

    @property
    def called(self) -> bool:
        """Whether it has called HQ, which is when HQ first keeps a row of it."""

        return not self.identity._state.adding

    @property
    def role_label(self) -> str:
        return Role(self.role).label if self.role else ""

    @property
    def acts_for_nobody(self) -> bool:
        """Signed in by a person who holds no role, so every call it makes is refused."""

        return self.identity.person_id is not None and not self.role


def standings(viewer=None) -> list[AgentStanding]:
    """Every agent HQ has seen, and each client that signs in as itself
    (``machine_clients``) or that HQ grants for people (``person_clients``) and
    has not called yet, by name.

    Each carries its devices, marked ``yours`` where ``viewer`` is the one to
    approve them, and the listen streams it holds open.
    """

    seen = list(identities().values())
    waiting = machine_clients() - {identity.client_id for identity in seen if not identity.person_key}
    granted = person_clients() - waiting - {identity.client_id for identity in seen}
    names = client_names()
    listed = sorted(
        (*seen, *(AgentIdentity(client_id=client) for client in waiting | granted)),
        key=lambda identity: (agent_label(identity, names).casefold(), identity.client_id, identity.person_key),
    )
    clients = sorted({identity.client_id for identity in listed})
    activity = recent_activity(clients, entries=viewer is None or reads_page(web_principal(viewer), "core:audit_list"))
    devices = device_rows(seen, viewer)
    found = []
    for identity in listed:
        subject = subject_of(identity.client_id, identity.person_key)
        for_people = identity.client_id in granted
        found.append(
            replace(
                # Taken, so no event is under two rows: a client's own sign-in is listed first.
                _standing(identity, activity.pop((identity.client_id, identity.person_id), Activity())),
                subject=subject,
                name=agent_name(identity, names),
                label=agent_label(identity, names),
                devices=devices.get(identity.pk, ()),
                streams=Streams.of(subject),
                grant=grant_standing(identity.client_id, for_people=for_people or bool(identity.person_key)),
                for_people=for_people,
                page=client_page(identity.client_id),
            )
        )
    return found


def ungranted(found: list[AgentStanding]) -> list[tuple[str, str]]:
    """Each other client registered in Pocket ID, by its client id and name:
    HQ cannot tell an agent among them from an app people sign in to."""

    names = client_names()
    left = app_clients() - {standing.identity.client_id for standing in found}
    return sorted(((client, names[client]) for client in left), key=lambda each: (each[1].casefold(), each[0]))


def prompts(found: list[AgentStanding]) -> list[DevicePrompt]:
    """Each device in ``found`` awaiting the approval of the person they were read for."""

    return [
        DevicePrompt(standing.name, device, device.record)
        for standing in found
        for device in standing.devices
        if device.standing is DeviceStanding.AWAITING and device.yours and device.record is not None
    ]


def device_rows(identities: list[AgentIdentity], viewer=None) -> dict[int, tuple[DeviceRow, ...]]:
    """Each of ``identities``' devices, by the identity's key: its records, then
    the addresses it was refused from as unplaceable, each with what it did for
    its person over the window."""

    if not identities:
        return {}
    clients = {identity.pk: identity.client_id for identity in identities}
    governs = viewer is not None and web_principal(viewer).permits(Capability.GOVERN_AGENTS)
    activity = _device_activity(sorted(set(clients.values())))
    found: dict[int, list[DeviceRow]] = {}
    records = tuple(
        AgentDevice.objects.filter(identity_id__in=clients).select_related("person", "approved_by", "blocked_by")
    )
    signed = dict(
        LinkedAccount.objects.filter(
            provider=LinkedAccount.Provider.TAILNET, user_id__in={record.person_id for record in records}
        ).values_list("user_id", "login")
    )
    for record in records:
        client = clients[record.identity_id]
        yours = governs and (record.person_id is None or (viewer is not None and record.person_id == viewer.pk))
        person = record.person
        found.setdefault(record.identity_id, []).append(
            DeviceRow(
                agent_devices.recorded(record),
                record.name or record.node_id,
                record.first_seen,
                record.last_seen,
                activity.get((client, record.person_id, record.node_id), Activity()),
                os=record.os,
                owner=record.owner,
                record=record,
                yours=yours,
                owned_by_person=person is not None
                and bool(tailnet_agreement_of(record.owner, person, signed.get(person.pk, ""))),
            )
        )
    unplaced = _unplaced(sorted(set(clients.values())))
    for identity in identities:
        if rows := unplaced.pop((identity.client_id, identity.person_id), None):
            found.setdefault(identity.pk, []).extend(rows)
    return {key: tuple(rows) for key, rows in found.items()}


def _device_activity(clients: list[str]) -> dict[tuple[str, int | None, str], Activity]:
    """What each client did for each person from each device since ``RECENT`` ago, in one query."""

    rows = _events_of(clients).exclude(device="").values("actor", "user", "device").annotate(**_tally())
    return {(row["actor"], row["user"], row["device"]): _counts(row) for row in rows}


def _unplaced(clients: list[str]) -> dict[Whose, list[DeviceRow]]:
    """The addresses each client was refused from for each person because no tailnet device
    sent the call. tailscaled not answering is HQ's failure, not a device's,
    so it stands with the agent's refusals and never as a device."""

    rows = (
        _events_of(clients)
        .filter(DENIED, device="", reason=Code.DEVICE_UNKNOWN)
        .annotate(address=_text("source"))
        .exclude(address="")
        .values("actor", "user", "address")
        .annotate(**_tally(), first=Min("created_at"), last=Max("created_at"))
        .order_by("actor", "user", "address")
    )
    found: dict[Whose, list[DeviceRow]] = {}
    for row in rows:
        found.setdefault((row["actor"], row["user"]), []).append(
            DeviceRow(
                DeviceStanding.UNPLACEABLE,
                row["address"],
                row["first"],
                row["last"],
                _counts(row),
                address=row["address"],
                refusal=Code.DEVICE_UNKNOWN,
            )
        )
    return found


def _events_of(clients: list[str]):
    # HQ noting it saw an agent or one of its devices, or a person changing
    # either, is not something the agent did.
    labels = audited_labels()
    return (
        AuditLog.objects.filter(actor__in=clients, created_at__gte=timezone.now() - RECENT)
        .exclude(object_type__in=(labels[AgentIdentity], labels[AgentDevice]))
        .annotate(reason=_text("reason"))
    )


def _tally() -> dict[str, Aggregate]:
    """The counts an ``Activity`` holds, over ``_events_of``'s events."""

    return {
        "changes": Count("id", filter=~DENIED),
        "refused": _refusals(),
        "limited": _refusals(Q(reason__in=LATER_CODES)),
    }


def _counts(row: Mapping[str, int]) -> Activity:
    """The ``Activity`` a row annotated with ``_tally`` holds."""

    return Activity(changes=row["changes"], refused=row["refused"], limited=row["limited"])


def _standing(identity: AgentIdentity, activity: Activity) -> AgentStanding:
    # What its token carried, as far as HQ's declared grant lets it in: a
    # client HQ grants nothing holds nothing, whatever its last token said.
    allowed = drawn_api().allowed(identity.client_id, identity.person_key)
    granted = agent_grant(identity.granted if allowed is None else allowed.intersection(identity.granted))
    person = identity.person
    if person is None:
        # Its next token asks for what HQ declares, so that is what is in
        # force; with no API of HQ's to declare it, what its last one carried.
        declares = granted if allowed is None else allowed
        read = client_read(identity.client_id)
        extra = set(read.holds) - set(machine_grant(identity.client_id)) if read is not None else ()
        return AgentStanding(
            identity,
            tuple(sorted(declares & machine_grantable())),
            activity,
            secret=read is not None and bool(read.secrets),
            undeclared=tuple(sorted(extra)),
        )
    role = roles.role_of(person)
    # A person with no role holds nothing, so nothing is in force: the token
    # itself is refused (``security.agent_principal``), and the page says why.
    held = roles.grants(role)
    in_force = agent_grant(granted, held)
    return AgentStanding(
        identity,
        tuple(sorted(in_force)),
        activity,
        beyond_role=tuple(sorted(granted - in_force)),
        missing=tuple(sorted(agent_grant(agent_grantable(), held) - granted)),
        role=role,
        role_confirmed=person.person_role.resolved_at if role else None,
    )


def recent_activity(clients: list[str], *, entries: bool) -> dict[Whose, Activity]:
    """What each of ``clients`` did for each person since ``RECENT`` ago, read in
    one query, with its latest ``entries`` for a reader the audit log opens to."""

    if not clients:
        return {}
    by_agent = partial(Window, partition_by=[F("actor"), F("user")])
    events = (
        _events_of(clients)
        .annotate(
            rank=by_agent(RowNumber(), order_by=[F("created_at").desc(), F("id").desc()]),
            **{name: by_agent(count) for name, count in _tally().items()},
        )
        .filter(rank__lte=SHOWN)
        .select_related("user")
        .order_by("actor", "user", "rank")
    )
    found: dict[Whose, list[AuditLog]] = {}
    for event in events:
        found.setdefault((event.actor, event.user_id), []).append(event)
    return {
        agent: replace(_counts(vars(latest[0])), latest=tuple(latest) if entries else ())
        for agent, latest in found.items()
    }


def _refusals(among: Q | None = None) -> Sum:
    return Sum(Case(When(DENIED & among if among else DENIED, then=_each()), default=Value(0)))


def _each() -> Coalesce:
    # A coalesced refusal stands for every call it counted.
    return Coalesce(Cast(KeyTextTransform(denials.COUNT, "metadata"), IntegerField()), Value(1))


def _text(key: str) -> Cast:
    # A key read as plain text. Compared as a key transform, SQLite reads each
    # value it is compared with as JSON, which a client id is not.
    return Cast(KeyTextTransform(key, "metadata"), CharField())
