"""Everything HQ derives about its connections, for every adapter.

The connections page, the HTTP API, MCP, the CLI and the SDK read this one
projection: each connection with what its credential can see and how fresh,
what the provider refused and the credential fix, its last activity and any
read asked for; the summary counts; and the security checks.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cache, partial
from operator import attrgetter, itemgetter
from typing import Any

from hq.domains.control_plane.observations import OBSERVATIONS
from hq.platform.core.audit import last_activity
from hq.platform.core.audit_words import summary_of
from hq.platform.core.models import AuditLog
lazy from hq.domains.control_plane.connection_kinds import connection_kinds
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.application.url_query import with_query

from ..action_links import offer, read_now
from ..cadence import ControllerSweepCommand, controller_possible
from ..derived_inputs import owed
from ..derived_reads import serialize_check, serialize_measurement, tally
from ..entity_links import EntityLink, entity_link
from ..facts import records_for_connection
from ..findings.steps import ByHand, Do
from ..freshness import Freshness, freshness
from ..json_schemas import as_written
from ..problems import problem_counts
from ..projection import iso, page_of, projected, projection_scope
from ..read_requests import ASKED_OF
from ..record_errors import RecordNotFound
from ..records import saves as record_saves
from ..records.saves import Later
from ..references import Kind
from ..security import Principal
from ..security_checks import estate_inputs, security_checks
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
from .rows import offered_rows
from .security import CredentialChecks, credential_checks
from .setup import ProviderSetup, setups
lazy from .. import domains
lazy from ..relationships import links_held
lazy from .answers import (
    AbilityPart,
    ConnectionsPage,
    ConnectionStandingRecord,
    CredentialRow,
    LastActivityPart,
    OldestReading,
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
    # The step that lets HQ change things through it, for one that only reads
    # and could.
    allow_changes: ByHand | Do | None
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
    # How many relationships each node of the map has, asked as late.
    link_counts: Callable[[], Mapping[str, int]] = dict

    @property
    def read_now(self) -> ActionLink | None:
        """A read of it now, offered only where HQ reads something through it."""

        return self.refresh if self.reads else None

    @property
    def problems(self) -> int:
        """How many problems are open about it; ``problems_url`` is Notifications showing only those."""

        return self.problem_counts().get(entity_link("connection", self.instance.label).url, 0)

    @property
    def links(self) -> int:
        """How many relationships the map draws of it."""

        return self.link_counts().get(Kind.CONNECTION.of(f"{self.group.spec.name}:{self.instance.id}"), 0)

    @property
    def problems_url(self) -> str:
        about = entity_link("connection", self.instance.label).url
        return with_query(reverse("notifications"), {"about": about}) if self.problems else ""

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
            secret_store=self.instance.secret_store,
            reach=Later(lambda: self.reach.as_dict() if self.reach is not None else None),
            sight=Later(lambda: _sight(sight) if sight is not None else None),
            would_also_see=self.more_scope,
            credential_fix=self.fix,
            last_activity=(
                record_saves.row(event, LastActivityPart, summary=summary_of(event), audit_id=event.pk)
                if event is not None
                else None
            ),
            read_now=self.read_now,
            read_requested_at=self.read_requested_at,
        )


def _newest(sight: Sight, instance: ConnectionInstance) -> dict[str, Any]:
    """The newest record of a reading no subject joins, and when it happened:
    the latest by its spec's ``at``, or its one record where it says more than
    the reading's name. The sweep's own time is the sight's, said beside it."""

    spec = OBSERVATIONS.get(sight.kind)
    if spec is None or spec.joins_by or spec.withheld:
        return {}
    records = list(records_for_connection(spec.record, instance.connection_ref))
    dated = [(at, record) for record in records if (at := spec.at(record)) is not None]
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
    # How to connect each provider that has no connection yet: every one, on a
    # fresh install.
    setups: tuple[ProviderSetup, ...]
    # The same for each provider already connected: a second account of one is
    # still a connection to add, so the page always offers a way to add one.
    again: tuple[ProviderSetup, ...]
    oldest: ConnectionInstance | None
    credentials: CredentialChecks
    # HQ's own, read from the estate checks above.
    security_checks: Measurement
    read_all: ActionLink | None
    reading_everything_since: datetime | None

    @property
    def to_connect(self) -> tuple[ProviderSetup | ConnectionGroup, ...]:
        """Everything not yet connected: each service, and each family set up on its own."""

        return (*self.setups, *self.unconfigured)

    @property
    def connection_count(self) -> int:
        return self.credentials.lifecycles.total()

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

        return self.credentials.lifecycles.drawn(state for state in Lifecycle if state.tone.acted_on)

    @property
    def purposes(self) -> tuple[tuple[str, tuple[ConnectionRow, ...]], ...]:
        """The rows under what each is used for, in the rows' order."""

        found: dict[str, list[ConnectionRow]] = {}
        for row in self.rows:
            found.setdefault(row.used_for, []).append(row)
        return tuple((label, tuple(rows)) for label, rows in found.items())

    @property
    def all_custodied(self) -> bool:
        found = self.credentials
        return bool(self.connection_count) and (found.external_custody_count == self.connection_count)

    def as_dict(self) -> ConnectionsPage:
        """The derived facts, for the API, MCP, CLI and SDK."""

        lifecycles, oldest = self.credentials.lifecycles, self.oldest
        held = {result.check.id for result in self.security_checks.results}
        return {
            **page_of(self.rows, each=ConnectionRow.as_dict),
            "summary": {
                "attention": lifecycles.toned(Tone.SERIOUS, Tone.ATTENTION),
                "healthy": lifecycles.toned(Tone.GOOD),
                "unverified": lifecycles.toned(Tone.NEUTRAL),
                "oldest": record_saves.row(oldest, OldestReading) if oldest is not None else None,
            },
            "security_checks": {
                "advanced": self.security_checks.enforced,
                **serialize_measurement(self.security_checks),
            },
            "credential_checks": {
                "checks": [
                    serialize_check(result) for result in self.credentials.checks.results if result.check.id not in held
                ]
            },
            "not_connected": [
                {"family": group.spec.name, "detail": group.spec.empty_message}
                for group in self.groups
                if not group.connections
            ],
            "reading_everything_since": iso(self.reading_everything_since),
        }


def _pending_reads() -> tuple[dict[str, datetime], datetime | None]:
    """When each connection's read was asked for, and a pending read of everything."""

    by_ref = {row.subject: row.asked_at for row in owed() if row.kind == ASKED_OF and row.asked_at}
    return by_ref, by_ref.pop("", None)


def _rows(
    groups: tuple[ConnectionGroup, ...],
    controller_refs: dict[str, str],
    principal: Principal,
    pending: dict[str, datetime],
) -> tuple[ConnectionRow, ...]:
    sights = sight_by_connection()
    fixes = credential_fixes()
    events = last_activity(connection.instance.connection_ref for group in groups for connection in group.connections)
    reach = connection_reach(view.instance for group in groups for view in group.connections)
    used_for = _used_for()
    read_only = {
        row.connection_ref
        for row in offered_rows()
        if not row.manages
        and (sight := sights.get(row.connection_ref))
        and (sight.manages or connection_kinds()[row.provider].writes)
    }
    # Shared by every row, and judged once, by the first that is asked.
    open_problems = cache(partial(problem_counts, principal))
    links = cache(partial(links_held, principal=principal))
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
                    allow_changes=fix.allow_changes if fix is not None and ref in read_only else None,
                    last_event=events.get(ref),
                    refresh=(
                        offer(read_now(ControllerSweepCommand((ref,))), principal) if ref in controller_refs else None
                    ),
                    read_requested_at=pending.get(ref),
                    reach=reach.get(ref),
                    used_for=used_for.get(group.spec.name, ""),
                    problem_counts=open_problems,
                    link_counts=links,
                )
            )
        # Within its group, a connection that needs a person comes first.
        rows.extend(sorted(found, key=lambda row: not row.lifecycle.tone.acted_on))
    # Under what each is used for, in the order the first of each appears: the
    # sort is stable, so the controller's connections still lead.
    order = {name: place for place, name in enumerate(dict.fromkeys(row.used_for for row in rows))}
    return tuple(sorted(rows, key=lambda row: order[row.used_for]))


@projected
def _used_for() -> dict[str, str]:
    """The part of HQ that declares each connection type, by the type's name.

    A part is named as the navigation names it: the group its pages sit under,
    else its own label. Derived from who declares the type, so an extension's
    connections fall under the extension without the host naming it.
    """

    found: dict[str, str] = {}
    for domain in domains.all_domains():
        if domain.integration.connections is None:
            continue
        named = next((item.group for item in domain.navigation if item.group), "") or domain.label
        for spec in domain.integration.connections():
            found[spec.name] = named
    return found


def connections_context(*, principal: Principal) -> ConnectionsContext:
    """Every fact HQ derives about its connections, derived once.

    Each family is shown only to a principal its spec permits.
    """

    with projection_scope():
        groups = connection_catalog(principal=principal)
        core = next((group for group in groups if group.spec.name == CONTROLLER_CONNECTIONS), None)
        controller = core.connections if core else ()
        controller_refs = {
            view.instance.connection_ref: view.instance.kind for view in controller if view.instance.connection_ref
        }
        pending, everything = _pending_reads()
        rows = _rows(groups, controller_refs, principal, pending)
        possible = controller_possible()
        every = setups() if possible else ()
        connected = frozenset(row.provider for row in offered_rows())
        available = tuple(setup for setup in every if setup.provider not in connected)
        inputs = estate_inputs(groups)
        checks = security_checks(inputs)
        credentials = credential_checks(inputs)
        return ConnectionsContext(
            groups=groups,
            rows=rows,
            # With no controller connections yet, the setup list says what to add.
            unconfigured=tuple(
                group
                for group in groups
                if not group.connections
                and not (group.spec.name == CONTROLLER_CONNECTIONS and (available or not possible))
            ),
            setups=available,
            again=tuple(setup for setup in every if setup.provider in connected),
            # The oldest, named, because the page's honesty depends on the
            # staler half: the newest would describe every row as current.
            oldest=min(
                (row.instance for row in rows if row.instance.observed_at),
                key=attrgetter("observed_at"),
                default=None,
            ),
            credentials=credentials,
            security_checks=checks,
            read_all=offer(read_now(ControllerSweepCommand(every_connection=True)), principal),
            reading_everything_since=everything,
        )


def list_connection_standing(*, principal: Principal) -> ConnectionsPage:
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
