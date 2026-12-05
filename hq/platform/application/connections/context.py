"""Everything HQ derives about its connections, for every adapter.

The connections page, the HTTP API, MCP, the CLI and the SDK read this one
projection: each connection with what its credential can see and how fresh,
what the provider refused and the credential fix, its last activity and any
read asked for; the summary counts; the security posture; and HQ's own request
path. None of them derives a fact the others cannot return.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cache, partial
from operator import itemgetter
from typing import Any

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.platform.core.audit import last_activity
from hq.platform.core.models import AuditLog
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.application.url_query import with_query

from ..action_links import read_now_link
from ..derived_reads import serialize_check, serialize_measurement, serialize_path, tally
from ..entity_links import EntityLink, entity_link
from ..facts import records_for_connection
from ..freshness import Freshness, freshness
from ..json_schemas import as_written
from ..moments import moment
from ..path_model import ServicePath
from ..paths import hq_path
from ..posture import estate_inputs, posture
from ..problems import problem_counts
from ..projection import iso, page_of, projection_scope, read_once
from ..read_requests import forced_reads
from ..record_errors import RecordNotFound
from ..records import saves as record_saves
from ..records.saves import Later
from ..request.path import request_path
from ..security import Principal
from ..standards import Measurement
from ..tone import Tally, Tone
from ..workflow_contracts import ActionLink
from .catalog import (
    CONTROLLER_CONNECTIONS,
    ConnectionAbilityState,
    ConnectionGroup,
    ConnectionView,
    connection_catalog,
)
from .contracts import UNKNOWN_CREDENTIAL, ConnectionInstance
from .credential_mint import CredentialFix, credential_fixes
from .credential_sight import (
    READABLE,
    ProviderSight,
    Sight,
    SightState,
    Standing,
    fed_kinds,
    read_through,
    sight_by_connection,
)
from .lifecycle import Lifecycle
from .reach import ConnectionReach, connection_reach
from .security import ConnectionSecurityPosture, connection_security_posture
from .setup import ProviderSetup, guide_url, setups
lazy from .. import domains
lazy from .answers import (
    AbilityPart,
    ConnectionStandingRecord,
    CredentialRow,
    LastActivityPart,
    ReadPart,
    SeenPart,
)


@dataclass(frozen=True, slots=True)
class Read:
    """One thing a connection reads, named once for every place the row lists it.

    ``sight`` is what the last sweep found of it, for a kind a sweep reads.
    ``ability`` is what grants it, when the connection declares one.
    ``newest`` is its newest record, worded, and ``newest_at`` when that
    happened, for a reading whose records join no subject: shown nowhere else.
    """

    label: str
    sight: Sight | None = None
    ability: ConnectionAbilityState | None = None
    newest: EntityLink | None = None
    newest_at: datetime | None = None

    @property
    def whole(self) -> bool:
        """Whether its label is one name, kept on one line: the parts of another
        provider's kind are named together, and wrap between them."""

        return self.sight is None or self.sight.source != "part"

    @property
    def opens(self) -> bool:
        """Whether its part says more on the row's open line: what the last
        sweep found of it."""

        return self.sight is not None


@dataclass(frozen=True, slots=True)
class ConnectionRow:
    """One connection, and everything the page says beside it."""

    group: ConnectionGroup
    connection: ConnectionView
    sight: ProviderSight | None
    fix: CredentialFix | None
    last_event: AuditLog | None
    # The controller's read of it, where the reader may ask for one.
    refresh: ActionLink | None
    read_requested_at: datetime | None
    reach: ConnectionReach | None = None
    # The part of HQ that uses it, as its navigation names that part.
    used_for: str = ""
    # How many problems are open about each page, asked only when a row's
    # count is read, since it judges every finding.
    problem_counts: Callable[[], Mapping[str, int]] = dict

    @property
    def read_now(self) -> ActionLink | None:
        """A read of it now, offered only where HQ reads something through it."""

        return self.refresh if self.reads else None

    @property
    def problems(self) -> int:
        """How many problems are open about it; ``problems_url`` is the queue showing only those."""

        return self.problem_counts().get(entity_link("connection", self.instance.label).url, 0)

    @property
    def problems_url(self) -> str:
        about = entity_link("connection", self.instance.label).url
        return with_query(reverse("action_items"), {"about": about}) if self.problems else ""

    @property
    def reads(self) -> tuple[Read, ...]:
        """Everything the connection reads, by name.

        Every kind a sweep reads through this connection, as the sweep found it,
        and each reading ability no sweep makes (a lookup, an observer). A kind
        a sweep reads through another connection of the same provider is that
        connection's, so it is not listed here as an ability either.
        """

        granted = {state.ability.name: state for state in self.connection.abilities}
        sights = self.sight.sights if self.sight is not None else ()
        swept = set(fed_kinds(self.sight.provider)) if self.sight is not None else set()
        reads = (
            *(
                Read(sight.label, sight=sight, ability=granted.get(sight.kind), **_newest(sight, self.instance))
                for sight in sights
            ),
            *(
                Read(state.ability.label, ability=state)
                for state in self.connection.abilities
                if not state.ability.effect.changes and state.ability.name not in swept
            ),
        )
        return tuple(sorted(reads, key=lambda read: read.label))

    @property
    def unread_said(self) -> str:
        """How many of ``reads`` a sweep owes did not read whole, by state
        ("1 never read"), or "" when every one did. The Reads cell names each
        read, so the row never counts them again beside it."""

        unread = Tally(
            read.sight.state
            for read in self.reads
            if read.sight is not None and read.sight.state != READABLE and not read.sight.asked_only
        )
        return ", ".join(f"{count} {state.label.lower()}" for count, state in unread.drawn(SightState))

    @property
    def changes(self) -> tuple[ConnectionAbilityState, ...]:
        """What the connection's credential lets HQ change."""

        return tuple(state for state in self.connection.abilities if state.ability.effect.changes)

    @property
    def changes_only(self) -> bool:
        """Whether its credential reads nothing and only lets HQ change things:
        the Reads cell then says so and names what it changes, since an empty
        one beside "Working" reads as a reading gone missing."""

        return not self.reads and bool(self.changes)

    @property
    def more_scope(self) -> tuple[str, ...]:
        return self.sight.more_scope if self.sight is not None else ()

    @property
    def instance(self) -> ConnectionInstance:
        return self.connection.instance

    @property
    def lifecycle(self) -> Lifecycle:
        return self.connection.lifecycle

    @property
    def state_label(self) -> str:
        return self.lifecycle.label

    def as_dict(self) -> ConnectionStandingRecord:
        # Every ability and every sight is under ``reads`` or ``changes``, the
        # lists the page draws, so no client rebuilds them from the parts.
        connection, instance, sight, event = self.connection, self.instance, self.sight, self.last_event
        return record_saves.row(
            instance,
            ConnectionStandingRecord,
            credential_model=None if instance.credential_model == UNKNOWN_CREDENTIAL else instance.credential_model,
            status=self.lifecycle.tone,
            status_label=self.state_label,
            lifecycle=self.lifecycle,
            authority=connection.authority,
            actions=connection.actions,
            reads=Later(lambda: [_read(read) for read in self.reads]),
            changes=Later(lambda: [serialize_ability(state) for state in self.changes]),
            family=self.group.spec.name,
            family_label=self.group.spec.label,
            used_for=self.used_for,
            open_problems=Later(lambda: self.problems),
            secret_store=self.group.spec.secret_store,
            reach=Later(lambda: self.reach.as_dict() if self.reach is not None else None),
            sight=Later(lambda: _sight(sight) if sight is not None else None),
            would_also_see=self.more_scope,
            credential_fix=self.fix,
            last_activity=record_saves.row(event, LastActivityPart, audit_id=event.pk) if event is not None else None,
            read_now=self.read_now,
            read_requested_at=self.read_requested_at,
        )


def _newest(sight: Sight, instance: ConnectionInstance) -> dict[str, Any]:
    """The newest record of a reading no subject joins, and when it happened:
    the latest by its spec's ``at``, or its one record where it says more than
    the reading's name. The sweep's own time is the sight's, said beside it."""

    spec = OBSERVATIONS.get(sight.kind)
    if spec is None or spec.joins or spec.withheld:
        return {}
    records = list(records_for_connection(spec.kind, instance.connection_ref))
    dated = [(at, record) for record in records if (at := moment(spec.at(record))) is not None]
    if dated:
        at, record = max(dated, key=itemgetter(0))
    elif len(records) == 1:
        at, record = None, records[0]
    else:
        return {}
    newest = entity_link(spec.kind, "", record=record)
    if at is None and not newest.detail and newest.label in (spec.label, sight.label):
        return {}
    return {"newest": newest, "newest_at": at}


def _sight(sight: ProviderSight) -> CredentialRow:
    return record_saves.row(sight, CredentialRow, tally=tally(sight))


def _read(read: Read) -> ReadPart:
    return {
        "label": read.label,
        "sight": _seen(read.sight) if read.sight is not None else None,
        "ability": serialize_ability(read.ability) if read.ability is not None else None,
        "newest": as_written(read.newest) if read.newest is not None else None,
        "newest_at": iso(read.newest_at),
    }


def _seen(sight: Sight) -> SeenPart:
    aged = Standing.of(sight).age
    return record_saves.row(sight, SeenPart, freshness=aged.state, freshness_label=aged.label)


@dataclass(frozen=True, slots=True)
class ConnectionsContext:
    groups: tuple[ConnectionGroup, ...]
    rows: tuple[ConnectionRow, ...]
    unconfigured: tuple[ConnectionGroup, ...]
    unconnected_providers: tuple[ProviderSight, ...]
    # How to connect each provider that has no connection yet: every one, on a
    # fresh install.
    setups: tuple[ProviderSetup, ...]
    # The same for each provider already connected: a second account of one is
    # still a connection to add, so the page always offers a way to add one.
    again: tuple[ProviderSetup, ...]
    unlabeled: tuple[str, ...]
    oldest: ConnectionInstance | None
    # The estate alone, the same for every caller.
    estate_posture: ConnectionSecurityPosture
    # HQ's standard, read from the estate checks above.
    standard: Measurement
    # With the request's admission joined in, where there is a request.
    posture: ConnectionSecurityPosture
    hq_path: ServicePath | None
    # ``hq_path`` from the caller's device, where there is a request.
    caller_path: ServicePath | None
    read_all: ActionLink | None
    reading_everything_since: datetime | None
    answers_request: bool

    @property
    def to_connect(self) -> tuple[ProviderSetup | ConnectionGroup, ...]:
        """Everything not yet connected: each service, and each family set up on its own."""

        return (*self.setups, *self.unconfigured)

    @property
    def guide(self) -> str:
        """Where adding a connection is written down."""

        return guide_url()

    @property
    def connection_count(self) -> int:
        return self.estate_posture.lifecycles.total()

    @property
    def oldest_name(self) -> str:
        """What the page calls ``oldest``, as its row names it."""

        return entity_link("connection", self.oldest.label).label if self.oldest else ""

    @property
    def oldest_reading(self) -> Freshness | None:
        """How current ``oldest`` is, by its provider's cadence."""

        return freshness(self.oldest.kind, self.oldest.observed_at) if self.oldest else None

    @property
    def attention_states(self) -> tuple[tuple[int, Lifecycle], ...]:
        """(count, state) for each state that needs a person, as the rows draw it."""

        return self.estate_posture.lifecycles.drawn(state for state in Lifecycle if state.tone.acted_on)

    @property
    def purposes(self) -> tuple[tuple[str, tuple[ConnectionRow, ...]], ...]:
        """The rows under what each is used for, in the rows' order."""

        found: dict[str, list[ConnectionRow]] = {}
        for row in self.rows:
            found.setdefault(row.used_for, []).append(row)
        return tuple((label, tuple(rows)) for label, rows in found.items())

    @property
    def all_custodied(self) -> bool:
        posture = self.estate_posture
        return bool(self.connection_count) and (posture.external_custody_count == self.connection_count)

    def as_dict(self) -> dict[str, Any]:
        """The derived facts, for the API, MCP, CLI and SDK."""

        estate = self.estate_posture
        return {
            **page_of(self.rows, each=ConnectionRow.as_dict),
            "summary": {
                "connections": self.connection_count,
                Tone.ATTENTION: estate.lifecycles.toned(Tone.SERIOUS, Tone.ATTENTION),
                "healthy": estate.lifecycles.toned(Tone.GOOD),
                "unverified": estate.lifecycles.toned(Tone.NEUTRAL),
                "externally_custodied": estate.external_custody_count,
                "all_custodied": self.all_custodied,
                "oldest": (
                    {
                        "label": self.oldest.label,
                        "connection_ref": self.oldest.connection_ref or None,
                        "observed_at": iso(self.oldest.observed_at),
                    }
                    if self.oldest is not None
                    else None
                ),
            },
            "standard": {"advanced": self.standard.enforced, **serialize_measurement(self.standard)},
            "not_connected": [
                {
                    "family": group.spec.name,
                    "label": group.spec.label,
                    "detail": group.spec.empty_message,
                }
                for group in self.unconfigured
            ]
            + [
                {
                    "provider": provider.provider,
                    "label": provider.label,
                    "sees": list(provider.sees),
                    "manages": list(provider.manages),
                    "requires": sorted({name for sight in provider.sights for name in sight.permissions}),
                }
                for provider in self.unconnected_providers
            ],
            "unclassified": list(self.unlabeled),
            "posture": {
                "state": estate.state,
                "summary": estate.summary,
                "checks": [serialize_check(result) for result in estate.results],
                "network_gate_enforced": estate.network_gate_enforced,
                "abilities": estate.ability_count,
                "dependencies": estate.dependency_count,
            },
            "hq_path": serialize_path(self.hq_path) if self.hq_path else None,
            "read_all": as_written(self.read_all) if self.read_all else None,
            "reading_everything_since": iso(self.reading_everything_since),
            # The posture's request half (how the request being answered
            # reached HQ) exists only where there is a request; the estate
            # half above is the same for every caller.
            "request": self._request() if self.answers_request else None,
        }

    def _request(self) -> dict[str, Any]:
        posture = self.posture
        caller = self.caller_path.primary if self.caller_path else None
        return {
            "headline": posture.headline,
            "state": posture.state,
            "channel": posture.connection.channel.label,
            "secure_transport": posture.connection.facts.secure,
            "trusted_proxies": posture.trusted_proxy_count,
            "checks": [serialize_check(result) for result in posture.admission],
            "caller": caller.hops[0].name if caller and caller.hops else None,
        }


def _pending_reads() -> tuple[dict[str, datetime], datetime | None]:
    """When each connection's read was asked for, and a pending read of everything."""

    by_ref: dict[str, datetime] = {}
    everything = None
    for read in forced_reads():
        if read.connection_ref:
            by_ref[read.connection_ref] = read.requested_at
        elif not read.kind:
            everything = read.requested_at
    return by_ref, everything


def _rows(
    groups: tuple[ConnectionGroup, ...],
    controller_refs: dict[str, str],
    principal: Principal,
    pending: dict[str, datetime],
) -> tuple[tuple[ConnectionRow, ...], tuple[ProviderSight, ...]]:
    sights, unconnected = sight_by_connection()
    fixes = credential_fixes()
    events = last_activity(connection.instance.connection_ref for group in groups for connection in group.connections)
    reach = connection_reach(
        (view.instance.connection_ref, view.instance.endpoint) for group in groups for view in group.connections
    )
    used_for = _used_for()
    # Shared by every row, and judged once, by the first that is asked.
    open_problems = cache(partial(problem_counts, principal))
    rows = []
    for group in groups:
        found = []
        for connection in group.connections:
            ref = connection.instance.connection_ref
            fix = fixes.get(ref)
            found.append(
                ConnectionRow(
                    group=group,
                    connection=connection,
                    sight=sights.get(ref)
                    if ref in controller_refs
                    else read_through(connection.instance.kind, connection.instance.label),
                    fix=fix if fix is not None and fix.needed else None,
                    last_event=events.get(ref),
                    refresh=(read_now_link(principal, connection_refs=(ref,)) if ref in controller_refs else None),
                    read_requested_at=pending.get(ref),
                    reach=reach.get(ref),
                    used_for=used_for.get(group.spec.name, ""),
                    problem_counts=open_problems,
                )
            )
        # Within its group, a connection that needs a person comes first.
        rows.extend(sorted(found, key=lambda row: not row.lifecycle.tone.acted_on))
    # Under what each is used for, in the order the first of each appears: the
    # sort is stable, so the controller's connections still lead.
    order = {name: place for place, name in enumerate(dict.fromkeys(row.used_for for row in rows))}
    return tuple(sorted(rows, key=lambda row: order[row.used_for])), unconnected


def _used_for() -> dict[str, str]:
    """The part of HQ that declares each connection type, by the type's name.

    A part is named as the navigation names it: the group its pages sit under,
    else its own label. Derived from who declares the type, so an extension's
    connections fall under the extension without the host naming it.
    """

    def load() -> dict[str, str]:
        found: dict[str, str] = {}
        for domain in domains.all_domains():
            if domain.integration.connections is None:
                continue
            named = next((item.group for item in domain.navigation if item.group), "") or domain.label
            for spec in domain.integration.connections():
                found[spec.name] = named
        return found

    return read_once("connections.used_for", load)


def connections_context(*, principal: Principal, request: Any = None) -> ConnectionsContext:
    """Every fact HQ derives about its connections, derived once.

    ``request``, where there is one, adds how it reached HQ. Each family is
    shown only to a principal its spec permits.
    """

    with projection_scope():
        groups = connection_catalog(principal=principal)
        core = next((group for group in groups if group.spec.name == CONTROLLER_CONNECTIONS), None)
        controller = core.connections if core else ()
        controller_refs = {
            view.instance.connection_ref: view.instance.kind for view in controller if view.instance.connection_ref
        }
        pending, everything = _pending_reads()
        rows, unconnected = _rows(groups, controller_refs, principal, pending)
        every = setups()
        connected = frozenset(controller_refs.values())
        available = tuple(setup for setup in every if setup.provider not in connected)
        inputs = estate_inputs(groups)
        standard = posture(inputs)
        estate = connection_security_posture(inputs, standard)
        # The request as its own page reads it, so both pages show one path.
        asked = request_path(request) if request is not None else None
        found = asked.connection if asked is not None else None
        walked = hq_path()
        return ConnectionsContext(
            groups=groups,
            rows=rows,
            # With no controller connections yet, the setup list says what to add.
            unconfigured=tuple(
                group
                for group in groups
                if not group.connections and not (group.spec.name == CONTROLLER_CONNECTIONS and available)
            ),
            unconnected_providers=unconnected,
            setups=available,
            again=tuple(setup for setup in every if setup.provider in connected),
            unlabeled=tuple(view.instance.label for view in controller if view.instance.kind == "unclassified"),
            # The oldest, named, because the page's honesty depends on the
            # staler half: the newest would describe every row as current.
            oldest=min(
                (row.instance for row in rows if row.instance.observed_at),
                key=lambda instance: instance.observed_at,
                default=None,
            ),
            estate_posture=estate,
            standard=standard,
            posture=(connection_security_posture(inputs, standard, connection=found) if found is not None else estate),
            hq_path=walked,
            caller_path=asked.path if asked is not None and walked is not None else None,
            read_all=read_now_link(principal, every_connection=True),
            reading_everything_since=everything,
            answers_request=request is not None,
        )


def list_connection_standing(*, principal: Principal) -> dict[str, Any]:
    """The connections page as one collection, for the registered read."""

    return connections_context(principal=principal).as_dict()


def get_connection_standing(connection_ref: str, *, principal: Principal) -> ConnectionStandingRecord:
    """One connection as its row says it, by connection ref or instance id."""

    found = next(
        (
            row
            for row in connections_context(principal=principal).rows
            if connection_ref in (row.instance.connection_ref or None, row.instance.id)
        ),
        None,
    )
    if found is None:
        raise RecordNotFound("No connection has that reference.")
    return found.as_dict()


def serialize_ability(state: ConnectionAbilityState) -> AbilityPart:
    given = {"evidence": state.evidence, "available": state.available, "action": state.action}
    return record_saves.row(state.ability, AbilityPart, missing_scopes=state.missing_scopes, **given)
