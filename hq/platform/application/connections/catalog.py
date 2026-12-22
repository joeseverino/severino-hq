"""The connections page's reading of every connection.

Each connection grouped by family, what it may do and why, and the evidence
behind each ability. The API serializes the same view.
"""

from collections.abc import Iterable
from dataclasses import KW_ONLY, dataclass, replace

from django.core.exceptions import ImproperlyConfigured

from ..action_links import (
    ActionLink,
    Press,
    connection_action_links,
    connection_relationship_link,
    offer,
    recommend_connection_action,
)
from ..contracts import SCOPE_NAME, endpoint_has_private_parts
from ..effects import Effect
from ..freshness import freshness, last_read
from ..integrations import held_graph
from ..labels import dotted, say
from ..moments import when
from ..projection import read_once
from ..security import Principal
from ..tone import Tone
from ..ui import counted

# Declared next to the domains that emit them, so a gateway can import the
# record without importing this reader. Re-exported here as the one name
# callers already use.
from .contracts import (
    ConnectionAbility,
    ConnectionInstance,
    ConnectionLink,
    ConnectionSpec,
)
from .lifecycle import WORKING, Lifecycle, connection_standings, connection_use, probed, standing
lazy from ..capabilities import command_spec
lazy from ..entity_links import entity_link
lazy from ..routes import reverse
lazy from ..url_query import with_query
lazy from ..web_addresses import link_url
lazy from .credential_sight import Sight, Standing, read_through, sight_by_connection, stale_readings, unread

# The family the controller observes on HQ's behalf. It leads every inventory
# because it is the one the page is about; the gateways beside it are the
# exceptions that reach out on their own.
CONTROLLER_CONNECTIONS = "infrastructure.controllers"


@dataclass(frozen=True, slots=True)
class ConnectionGroup:
    """A permitted spec beside the instances it produced."""

    spec: ConnectionSpec
    connections: tuple[ConnectionView, ...]


# What proves a connection may perform an ability. Each is a different claim,
# and the page says which one it is making rather than folding them into one
# "available".
EVIDENCE_LABELS = {
    "verified": "Permissions checked",
    "coarse": "Full account access",
    "not_applicable": "No key needed",
    "unverified": "Permissions not checked",
    "undeclared": "Permissions not checked",
    "unknown": "Permissions not reported",
    "missing": "Permission missing",
}
# The sentence behind each label, for the place that has room for one.
EVIDENCE_DETAILS = {
    "verified": "The service confirmed this credential has every permission this needs.",
    "coarse": "This credential has full account access. The service offers nothing narrower.",
    "not_applicable": "No key is needed for this.",
    "unverified": "HQ has not checked this credential's permissions.",
    "undeclared": "HQ has not checked this credential's permissions.",
    "unknown": "The service has not said which permissions this credential has.",
    "missing": "This credential lacks a permission this needs.",
}
# Evidence that settles the question: the ability may be performed and HQ can
# say why. The rest either cannot be performed or has not been shown.
PROVEN_EVIDENCE = frozenset({"verified", "coarse", "not_applicable"})

# What HQ can say about the credential's permissions, as the one line under
# the state. Blank where the owner can do nothing about it: a connection type
# that never says how its permissions are checked is HQ's gap, not a state of
# the connection.
AUTHORITY_LABELS = {
    "proven": "Permissions checked",
    "whole_account": "Credential has full account access",
    "undeclared": "",
    "unknown": "Permissions not reported",
    "missing": "Permission missing",
    "none": "HQ reads nothing through it",
}
# Authority the row shows only when it is expanded, whatever its state: true
# of the connection, and nothing to act on.
QUIET_AUTHORITY = frozenset({"whole_account"})


def permissions_missing(count: int) -> str:
    """How many permissions a credential lacks, in the words every row and its action say."""

    return counted(count, "permission missing", "permissions missing")


def grant_evidence(ability: ConnectionAbility, instance: ConnectionInstance) -> tuple[str, tuple[str, ...]]:
    """What proves this connection may perform this ability, and what is absent.

    The ability's grant model (what proof it needs) meets the instance's
    credential model (what kind of credential was observed).
    """

    # A keyless ability or credential has nothing to prove.
    if ability.grant == "none" or instance.credential_model == "none":
        return "not_applicable", ()
    # A whole-account credential satisfies any ability, and is named as such
    # because it is the opposite of least privilege.
    if ability.grant == "coarse" or instance.credential_model == "coarse":
        return "coarse", ()
    # Only a scoped requirement is checked scope by scope (one that needs none
    # holds): against every grant listed, else against what was granted and refused.
    if ability.required_scopes or ability.grant == "scoped":
        granted = set(instance.granted_scopes)
        if granted.issuperset(ability.required_scopes):
            return "verified", ()
        lacked = set(ability.required_scopes) - granted if instance.scopes_known else set(instance.refused_scopes)
        missing = tuple(scope for scope in ability.required_scopes if scope in lacked)
        return ("missing", missing) if missing else ("unknown", ())
    # What is left is a requirement nobody declared: unverified when the
    # provider could have been asked, undeclared when nothing is known.
    if instance.credential_model == "scoped":
        return "unverified", ()
    return "undeclared", ()


def connection_authority(evidence: Iterable[str]) -> str:
    """What HQ knows of a credential's permissions, from what proves each of its abilities."""

    evidence = set(evidence)
    if not evidence:
        return "none"
    if "missing" in evidence:
        return "missing"
    if "unknown" in evidence:
        return "unknown"
    if evidence & {"undeclared", "unverified"}:
        return "undeclared"
    # It works, and it is the opposite of least privilege: said as such rather
    # than folded into "proven".
    if "coarse" in evidence:
        return "whole_account"
    return "proven"


def instance_standing(instance: ConnectionInstance, authority: str) -> Lifecycle:
    """How one instance stands: as its controller's row says (``connection_standing``)
    where a controller reports it, else from what its family emitted."""

    reported = connection_standings().get((instance.controller_id, instance.connection_ref))
    if reported is not None and instance.connection_ref:
        return reported
    observed = instance.observed_at
    return standing(
        None
        if observed is None
        else probed(reachable=instance.status != Tone.SERIOUS, was_probed=instance.status != Tone.NEUTRAL),
        stale=freshness(instance.kind, observed).stale,
        authority=authority,
    )


@dataclass(frozen=True, slots=True)
class ConnectionAbilityState:
    ability: ConnectionAbility
    _: KW_ONLY
    available: bool | None
    missing_scopes: tuple[str, ...] = ()
    action: ActionLink | None = None
    evidence: str = "undeclared"

    @property
    def evidence_label(self) -> str:
        return EVIDENCE_LABELS[self.evidence]

    @property
    def evidence_detail(self) -> str:
        return EVIDENCE_DETAILS[self.evidence]

    @property
    def proven(self) -> bool:
        return self.evidence in PROVEN_EVIDENCE

    @property
    def evidence_tone(self) -> str:
        return Tone.SERIOUS if self.evidence == "missing" else ""


# Actions derived from the family's spec rather than from one connection.
FAMILY_ACTIONS = frozenset({"open", "manage", "set_up", "documentation"})


@dataclass(frozen=True, slots=True)
class ConnectionView:
    instance: ConnectionInstance
    abilities: tuple[ConnectionAbilityState, ...]
    actions: tuple[ActionLink, ...] = ()
    lifecycle: Lifecycle = Lifecycle.UNPROBED
    authority: str = "none"

    @property
    def state_line(self) -> str:
        """The one line under the state word, or "" when the word says it all.

        Since when for a state that has an age, the missing permissions for a
        credential that lacks them, and otherwise what HQ knows about the
        credential's permissions. A connection that needs no key has none to
        know about, and its name cell already says so.
        """

        observed = self.instance.observed_at
        if self.says_missing:
            return permissions_missing(len(self.missing_scopes))
        if self.lifecycle == Lifecycle.UNREPORTED:
            return say(t"Last reported {when(observed)}") if observed else ""
        if self.lifecycle in (Lifecycle.REVOKED, Lifecycle.UNAUTHORIZED):
            return ""
        if self.lifecycle == Lifecycle.STALE:
            return self.out_of_date
        if self.lifecycle == Lifecycle.READ_FAILED:
            return "; ".join(seen.failure for seen in self.unread)
        # One no probe reads is said by when HQ last used it, which proves its state.
        if self.lifecycle in (Lifecycle.REACHABLE, Lifecycle.UNREACHABLE) and (used := connection_use(self.instance)):
            return used.said
        if self.lifecycle == Lifecycle.UNREACHABLE:
            return say(t"Last tried {when(observed)}") if observed else ""
        if self.keyless_use:
            return ""
        return AUTHORITY_LABELS[self.authority]

    @property
    def out_of_date(self) -> str:
        """When what holds it out of date was last read: the connection
        itself where its own last read is past its tolerance, else the
        oldest reading through it that is, named. The row's one freshness."""

        observed = self.instance.observed_at
        if observed is not None and freshness(self.instance.kind, observed).stale:
            return last_read(observed)
        aged = stale_readings(sight_by_connection()[0].get(self.instance.connection_ref))
        oldest = min(((seen.observed_at, seen.label) for seen in aged if seen.observed_at), default=None)
        if oldest is None:
            return last_read(observed) if observed else ""
        return str(dotted(oldest[1], last_read(oldest[0])))

    @property
    def unread(self) -> tuple[Sight, ...]:
        """The readings through it that failed or came back empty, which hold
        it at ``READ_FAILED``."""

        if self.lifecycle != Lifecycle.READ_FAILED:
            return ()
        return unread(sight_by_connection()[0].get(self.instance.connection_ref))

    @property
    def state_url(self) -> str:
        """The open problems of the machine a reading listed none on, which
        name what it left unlisted; "" for any other state."""

        parts = [found.part for seen in self.unread for found in seen.emptied if found.part]
        return with_query(reverse("action_items"), {"about": entity_link("machine", parts[0]).url}) if parts else ""

    @property
    def says_fault(self) -> bool:
        """Whether ``state_line`` is drawn as a fault: a permission missing, or a reading failed."""

        return self.says_missing or self.lifecycle == Lifecycle.READ_FAILED

    @property
    def keyless_use(self) -> bool:
        """Whether nothing it does needs a key, so its credential has no permissions to know about."""

        return bool(self.abilities) and all(state.evidence == "not_applicable" for state in self.abilities)

    @property
    def missing_scopes(self) -> tuple[str, ...]:
        """Every permission its credential lacks, once."""

        lacked = (scope for state in self.abilities for scope in state.missing_scopes)
        return tuple(dict.fromkeys((*self.instance.refused_scopes, *lacked)))

    @property
    def says_missing(self) -> bool:
        """Whether ``state_line`` is the permissions it lacks, drawn as a fault."""

        return bool(self.missing_scopes) and (self.lifecycle in WORKING or self.lifecycle == Lifecycle.UNAUTHORIZED)

    @property
    def state_line_quiet(self) -> bool:
        """Whether ``state_line`` is shown only in the expanded row."""

        # A use that proves it working is a current value, which the state's word says alone.
        working = self.lifecycle == Lifecycle.REACHABLE and connection_use(self.instance) is not None
        return not self.says_missing and (self.authority in QUIET_AUTHORITY or working)

    @property
    def mixed_evidence(self) -> bool:
        """Whether the abilities differ in what proves them.

        When they agree, the connection's authority line already says it once,
        and repeating it under every ability would say one thing several times.
        """

        return len({state.evidence for state in self.abilities}) > 1

    @property
    def recommended_action(self) -> ActionLink | None:
        return next((action for action in self.actions if action.recommended), None)

    @property
    def other_actions(self) -> tuple[ActionLink, ...]:
        """Useful row actions, excluding this page and the promoted next move."""

        return tuple(action for action in self.actions if action.name != "open" and not action.recommended)

    @property
    def row_actions(self) -> tuple[ActionLink, ...]:
        """What is true of this connection rather than of its whole family.

        Documentation, Manage and Set up belong to the family, once. What stays
        on the row is the command this connection can run and its links on the
        map; one that deletes what it holds is its family's Manage page's, never
        a button beside the routine read.
        """

        return tuple(
            action
            for action in self.other_actions
            if action.name not in FAMILY_ACTIONS and action.effect is not Effect.DESTRUCTIVE
        )


def _validate_instance(spec: ConnectionSpec, instance: ConnectionInstance) -> ConnectionInstance:
    """``instance`` as its provider emitted it, once every part a page shows holds."""

    if not isinstance(instance, ConnectionInstance):
        raise ImproperlyConfigured(f"Connection {spec.name!r} emitted a non-ConnectionInstance.")
    if not instance.id.strip() or not instance.label.strip() or not instance.kind.strip():
        raise ImproperlyConfigured(f"Connection {spec.name!r} emitted an incomplete instance.")
    _check_reading(instance)
    _check_grants(instance)
    _check_relations(spec, instance)
    # The page says where a connection's secret is kept or that it needs none,
    # so one that holds a credential names its family's store.
    if not instance.keyless and not spec.secret_store.strip():
        raise ImproperlyConfigured(
            f"Connection {instance.id!r} holds a {instance.credential_model} credential, "
            f"so {spec.name!r} must name its secret_store."
        )
    return instance


def _check_reading(instance: ConnectionInstance) -> None:
    """Where a connection was read and by whom."""

    if instance.endpoint and endpoint_has_private_parts(instance.endpoint):
        raise ImproperlyConfigured(f"Connection {instance.id!r} endpoint contains private URL parts.")
    if instance.controller_id != instance.controller_id.strip():
        raise ImproperlyConfigured(f"Connection {instance.id!r} has an invalid controller id.")


def _check_grants(instance: ConnectionInstance) -> None:
    """The credential a connection holds and the scopes it reports granted."""

    for scopes in (instance.granted_scopes, instance.refused_scopes, instance.surplus_scopes):
        if len(scopes) != len(set(scopes)) or any(not SCOPE_NAME.fullmatch(scope) for scope in scopes):
            raise ImproperlyConfigured(f"Connection {instance.id!r} has invalid granted scopes.")
    if instance.credential_model == "none" and any(
        (instance.granted_scopes, instance.refused_scopes, instance.surplus_scopes, instance.scopes_known)
    ):
        raise ImproperlyConfigured(f"Connection {instance.id!r} is keyless but reports grants.")


def _check_relations(spec: ConnectionSpec, instance: ConnectionInstance) -> None:
    """What a connection names: its family's abilities, its links and its facts."""

    unknown = sorted(set(instance.ability_names) - {ability.name for ability in spec.abilities})
    if unknown:
        raise ImproperlyConfigured(f"Connection {instance.id!r} references unknown abilities: {', '.join(unknown)}.")
    if not all(_sound_link(link) for link in (*instance.targets, *instance.dependencies)):
        raise ImproperlyConfigured(f"Connection {instance.id!r} has an invalid relationship.")
    if any(not fact.label.strip() or not fact.value.strip() for fact in instance.facts):
        raise ImproperlyConfigured(f"Connection {instance.id!r} has an invalid fact.")


def _sound_link(link: ConnectionLink) -> bool:
    """Whether a link has a label, a safe address if any, and an exact resource key."""

    if not link.label.strip():
        return False
    if link.url and not link_url(link.url):
        return False
    return link.resource_key == link.resource_key.strip()


@dataclass(frozen=True, slots=True)
class ConnectionTotal:
    """How many connections a reader may see, the one count every page says,
    and how many of them HQ ships: a family that names no secret store holds
    nothing an operator supplied."""

    total: int
    built_in: int

    @property
    def added(self) -> int:
        return self.total - self.built_in


def connection_added(*, principal: Principal) -> bool:
    """Whether ``principal`` may see a connection someone added. Families are
    asked in the Connections page's order, the controller's first, and the
    first holding one answers, so a later family's provider runs only while
    every earlier one holds none."""

    return any(_connection_instances(spec) for spec in _permitted(principal) if spec.secret_store.strip())


def connection_total(*, principal: Principal) -> ConnectionTotal:
    """How many connections ``principal`` may see, and how many are built in.

    The Connections page lists each of these, keyless lookups included, so a
    figure leading there counts the same rows, of the same families.
    """

    counts = [(len(_connection_instances(spec)), not spec.secret_store.strip()) for spec in _permitted(principal)]
    return ConnectionTotal(sum(n for n, _ in counts), sum(n for n, built_in in counts if built_in))


def connection_catalog(*, principal: Principal) -> tuple[ConnectionGroup, ...]:
    """Every permitted connection family and its locally cached instances."""

    groups = []
    for spec in _permitted(principal):
        abilities = {ability.name: ability for ability in spec.abilities}
        groups.append(
            ConnectionGroup(
                spec,
                tuple(
                    _connection_view(spec, instance, abilities, principal) for instance in _connection_instances(spec)
                ),
            )
        )
    return tuple(groups)


def _permitted(principal: Principal) -> tuple[ConnectionSpec, ...]:
    """The families ``principal`` may read, whose providers alone may run for it.

    Composition order is domain order, which puts the Connections domain
    last. The inventory keeps the controller-observed family first and the
    rest in the order they were composed.
    """

    permitted = (spec for spec in held_graph().connections.values() if spec.permitted_to(principal))
    return tuple(sorted(permitted, key=lambda spec: spec.name != CONTROLLER_CONNECTIONS))


def _connection_instances(spec: ConnectionSpec) -> tuple[ConnectionInstance, ...]:
    """One family's instances, asked of its provider once per request."""

    def load() -> tuple[ConnectionInstance, ...]:
        instances = tuple(_validate_instance(spec, instance) for instance in spec.instance_provider())
        ids = [instance.id for instance in instances]
        if len(ids) != len(set(ids)):
            raise ImproperlyConfigured(f"Connection {spec.name!r} emitted duplicate instance ids.")
        return instances

    return read_once(f"connections.instances:{spec.name}", load)


def _ability_state(
    ability: ConnectionAbility, instance: ConnectionInstance, principal: Principal
) -> ConnectionAbilityState:
    evidence, missing = grant_evidence(ability, instance)
    # Unknown stays undecided; only absent proof closes the door.
    # Undeclared proof leaves the ability usable under HQ's own authorization,
    # and the evidence says so beside it rather than the page pretending
    # otherwise.
    available = None if evidence == "unknown" else evidence != "missing"
    return ConnectionAbilityState(
        ability,
        available=available,
        missing_scopes=missing,
        # Named for the command it opens, not for the ability that led here.
        # Several abilities are commonly performed by one command, and a button
        # labeled with the ability lands on a page that says something else.
        # A command about a record no resource lists is about this connection.
        action=_offered(ability.capability, instance, principal) if available else None,
        evidence=evidence,
    )


def _offered(capability: str, instance: ConnectionInstance, principal: Principal) -> ActionLink | None:
    """The command an ability is performed by, on its form, which chooses its record."""

    spec = command_spec(capability) if capability else None
    about = instance.id if spec and spec.target and spec.subject_resource is None else ""
    return offer(Press(capability, about, name="command"), principal) if spec else None


def _connection_view(
    spec: ConnectionSpec,
    instance: ConnectionInstance,
    abilities: dict[str, ConnectionAbility],
    principal: Principal,
) -> ConnectionView:
    states = tuple(_ability_state(abilities[name], instance, principal) for name in instance.ability_names)
    actions = connection_action_links(spec)
    relationship = connection_relationship_link(spec.name, instance.id)
    if relationship is not None:
        actions = (*actions, relationship)
    # One row action per destination: abilities performed by one command
    # share its action.
    seen: set[str] = {action.url for action in actions}
    for state in states:
        if state.action is not None and state.action.url not in seen:
            seen.add(state.action.url)
            actions = (*actions, state.action)
    instance = _read_through(instance)
    authority = connection_authority(state.evidence for state in states)
    view = ConnectionView(instance, states, (), instance_standing(instance, authority), authority)
    return replace(
        view,
        actions=recommend_connection_action(
            actions,
            unhealthy=view.lifecycle.tone.acted_on,
            missing_scope_count=len(view.missing_scopes),
            unknown_scope_count=sum(state.available is None for state in states),
        ),
    )


def _read_through(instance: ConnectionInstance) -> ConnectionInstance:
    """``instance``, observed as of what last came through it where it says
    nothing of its own: a failed read is a fault, and the newest answer is
    when it was last read."""

    found = read_through(instance.kind, instance.label) if instance.observed_at is None else None
    if found is None:
        return instance
    failed = [seen.tried_at for seen in found.sights if Standing.of(seen).failed and seen.tried_at]
    if not failed and found.answered_at is None:
        return instance
    return replace(instance, status=Tone.SERIOUS if failed else Tone.GOOD, observed_at=found.answered_at or max(failed))
