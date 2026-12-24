"""What HQ offers a reader to press or open: a press of a command as one value
(``Press``), what one reader is offered of it (``offer``), and links to pages.

An action link does not execute anything. It carries enough machine-readable
identity for web, API, MCP and topology to agree about the use case it names,
whose own command authorizes and runs it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import KW_ONLY, MISSING, dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any

lazy from hq.domains.control_plane.models import CapabilityRule

from .contracts import Effect, route_url
from .labels import lower_first
from .references import Kind
from .security import Principal
from .ui import ended
from .url_query import with_query
from .workflow_contracts import ActionLink
lazy from . import automation_runs, capabilities, capability_policy
lazy from .asks import ASK
lazy from .command_routes import command_reach, command_url
lazy from .connections.catalog import permissions_missing
lazy from .connections.setup import documentation
lazy from .integration_specs import TARGET
lazy from .private_fields import StandIn

if TYPE_CHECKING:
    from .cadence import ControllerSweepCommand
    from .connections.contracts import ConnectionSpec
    from .integration_specs import CapabilitySpec
    from .record_errors import Refused


_CONNECTION_ROUTES = (
    ("open", "Open connections", "web_route"),
    ("manage", "Manage", "management_route"),
    ("set_up", "Set up", "setup_route"),
)


def connection_action_links(spec: ConnectionSpec) -> tuple[ActionLink, ...]:
    """Resolve only the destinations a connection family declared."""

    actions = []
    seen: set[str] = set()
    for name, label, route in _CONNECTION_ROUTES:
        url = route_url(getattr(spec, route))
        if not url or url in seen:
            continue
        seen.add(url)
        actions.append(read_link(name, label, url))
    if url := documentation(spec):
        actions.append(read_link("documentation", "Documentation", url))
    return tuple(actions)


def read_link(
    name: str, label: str, url: str, *, reason: str = "", recommended: bool = False, refused: str = ""
) -> ActionLink:
    """A link that only opens a page: a read, by GET, that runs no command;
    unusable with ``refused`` where what it stands for cannot be done here now.

    The way every offer that is no command's is built, so only ``offer``
    gives one an effect, a method or a capability.
    """

    return _built(
        name=name, label=label, effect=Effect.READ, url=url, reason=reason, recommended=recommended, refusal=refused
    )


def open_link(name: str, url: str) -> tuple[ActionLink, ...]:
    """The page of the thing called ``name``, said by that name wherever the
    link stands apart from it; none without a page."""

    return (read_link("open", f"Open {name}", url),) if url else ()


def _built(**values: Any) -> ActionLink:
    """The link whose fields the page or command factory has derived."""

    link = object.__new__(ActionLink)
    for each in fields(ActionLink):
        value = values.get(each.name, each.default)
        if value is MISSING:
            raise TypeError(f"Missing link field: {each.name}")
        object.__setattr__(link, each.name, value)
    return link


def revived(values: Mapping[str, Any]) -> ActionLink:
    """A link read back from the form it is serialized in (an item's emitted
    actions), each field it leaves out at its default."""

    if unknown := values.keys() - {each.name for each in fields(ActionLink)}:
        raise TypeError(f"An action link has no {', '.join(sorted(unknown))}.")
    return _built(**{**values, "effect": Effect(values["effect"])})


def with_lead(link: ActionLink, *, leads: bool) -> ActionLink:
    """``link``, the press to make first only where it ``leads``."""

    return _built(**{**_fields_of(link), "recommended": leads})


def _fields_of(link: ActionLink) -> dict[str, Any]:
    return {each.name: getattr(link, each.name) for each in fields(ActionLink)}


def pressing_each(presses: Sequence[ActionLink], url: str) -> ActionLink:
    """One press that runs each of ``presses`` (one command at an address of
    its own each) through ``url``: their words and how many, the first to make."""

    first = presses[0]
    return _built(
        **{
            **_fields_of(first),
            "label": f"{first.label} {len(presses)}",
            "url": url,
            "method": "POST",
            "target": "",
            "recommended": True,
        }
    )


@dataclass(frozen=True, slots=True)
class Press:
    """A command HQ runs, the record it is about and what it is given: what a
    detector, a page and a stored row all name a press by.

    It says nothing of who reads it, so an answer kept for several readers
    holds presses, and ``offer`` says what one of them is shown. Its words are
    its command's; ``intent`` says others only where those would mislead."""

    capability: str
    # The record it is about, or the fields that name one where its route takes several.
    target: str | Mapping[str, str] = ""
    # What its address carries: the fields its form opens holding, the
    # workflow instance it is a step of, and where it returns to.
    given: Mapping[str, str | tuple[str, ...]] = field(default_factory=dict)
    _: KW_ONLY
    # The mode of its command it runs, by the words the command declares for it.
    variant: str = ""
    intent: str = ""
    # What it is for, by which a page places it (``ActionLink.name``), and why it is offered there.
    name: str = "remedy"
    reason: str = ""
    # What its route is addressed by, where it takes other than the record's key (a zone's mail page).
    at: Mapping[str, str] = field(default_factory=dict)
    # Its command's refusal as the answer that keeps it read it (``asked``); empty, it is
    # asked now. Loose, so an answer's schema that leaves a press out never builds a refusal's.
    answered: tuple[Any, ...] = field(default=(), compare=False)
    # What pressing it posts, by name, beside its address: one of its command's modes, a
    # field its view reads, what it acts on, or the ``next`` it returns to.
    sends: Mapping[str, str] = field(default_factory=dict)
    # Whether it opens its command's form to be filled, where a route of its own would run it at once.
    form: bool = False
    # Whether it is the press on its command's own confirmation, the one
    # place a command that destroys is posted from.
    confirms: bool = False
    # Whether it asks for its work where its command has a route only for that (``asks.AskMixin``).
    asks: bool = False
    # The page that offers each of several presses in the same words, which
    # stands for them where one row would repeat them.
    page: ActionLink | None = None

    def __post_init__(self) -> None:
        if capabilities.capability_spec(self.capability) is None:
            raise ValueError(f"{self.capability!r} is not a command HQ has.")
        if self.sends and self.opens:
            raise ValueError(f"A press of {self.capability} opens a page that asks, so it sends nothing.")
        # A press is a key of the findings a cause folds, so what it holds is frozen.
        # A stand-in opens no form, which would send it back to be stored.
        given = {name: value for name, value in self.given.items() if not isinstance(value, StandIn)}
        object.__setattr__(self, "given", frozendict(given))
        object.__setattr__(self, "at", frozendict(self.at))
        object.__setattr__(self, "sends", frozendict(self.sends))
        if isinstance(self.target, Mapping):
            object.__setattr__(self, "target", frozendict(self.target))

    @property
    def spec(self) -> CapabilitySpec:
        return capabilities.command_spec(self.capability)

    @property
    def label(self) -> str:
        return self.intent or self.spec.words(self.variant)

    @property
    def wanted(self) -> str:
        """What pressing it does, mid-sentence, its record by its key ("restart nightly-backup")."""

        if self.intent:
            return lower_first(self.intent)
        if automation_runs.runs_procedure(self.capability):
            # Its words are its playbook's title, which its repository wrote.
            return "run the playbook for it"
        phrase = self.spec.wanted(self.variant)
        return phrase.replace(TARGET, self.subject) if self.subject else phrase.replace(f" {TARGET}", "")

    @property
    def subject(self) -> str:
        """The one record it is about, by its key; "" for one named by several fields."""

        return "" if isinstance(self.target, Mapping) else self.target

    @property
    def opens(self) -> bool:
        """Whether it only opens a page that asks: its form, or, for a command
        that destroys, the confirmation it is posted from."""

        return self.form or (self.spec.effect is Effect.DESTRUCTIVE and not self.confirms)

    @property
    def reach(self) -> tuple[str, str]:
        """Where it is pressed, and how; no address where its command is not
        mounted. One that ``opens`` goes to the page its route draws, else to
        its command's own."""

        url, answers_get = command_reach(self.capability, self.at or self.target, ASK if self.asks else self.variant)
        posts = not answers_get or bool(self.sends) or self.confirms
        if posts and self.opens:
            named = self.target if isinstance(self.target, Mapping) else {}
            url, posts = command_url(self.capability, self.subject, **named), False
        return with_query(url, self.given) if url and self.given else url, "POST" if posts else "GET"

    @property
    def refused(self) -> Refused | None:
        """Why its command would be refused for its record now, whoever asks; None where it would run."""

        if self.answered:
            return self.answered[0]
        # Asked of every field the call carries, those it posts included, as the call itself is.
        return capabilities.refusal(self.capability, self.target, {**self.sends, **self.given})

    def asked(self) -> Press:
        """It with its command's refusal read once, for a derivation that
        keeps it to answer whoever reads it next: no reader's to vary."""

        return replace(self, answered=(self.refused,))


def offer(press: Press, reader: Principal) -> ActionLink | None:
    """``press`` as ``reader`` is offered it: None where they may not run it
    or it is not mounted; else its link, unusable with its ``refusal`` while
    its command would be refused (``capabilities.refusal``), and ``held`` where
    their call waits for a person.

    The one place a press becomes a link, for every page, row and answer. It
    is asked for the reader being answered, never inside an answer kept for
    another."""

    # A kept press may name a playbook's command its repository has since dropped.
    spec = capabilities.capability_spec(press.capability)
    decided = capability_policy.standing(spec, reader, press.subject or None) if spec else None
    url, method = press.reach
    if spec is None or decided is None or not url:
        return None
    refused = press.refused
    return _built(
        name=press.name,
        label=press.label,
        effect=spec.effect,
        url=url,
        method=method,
        capability=press.capability,
        target=press.subject,
        sends=frozendict(press.sends),
        reason=press.reason,
        refusal=refused.said if refused else "",
        fix_url=refused.fix_url if refused else "",
        settles=bool(refused and refused.settles),
        held=decided == CapabilityRule.Rule.APPROVE,
    )


READ_NOW_CAPABILITY = "infrastructure.controller.refresh"


def read_now(read: ControllerSweepCommand, name: str = "read_now") -> Press:
    """The press that asks the controller to read what ``read`` names now:
    connections, kinds or everything. Each rides in its address as a
    parameter ``read_now_payload`` reads back."""

    named = (*read.connection_refs, *read.kinds)
    given = {
        "connection_ref": tuple(read.connection_refs),
        "kind": tuple(read.kinds),
        "every_connection": "1" if read.every_connection else "",
    }
    return Press(
        READ_NOW_CAPABILITY,
        named[0] if len(named) == 1 else "",
        {key: value for key, value in given.items() if value},
        variant="all" if read.every_connection else "",
        name=name,
        reason="Reads it again now.",
        asks=True,
    )


def read_now_payload(*sources) -> dict[str, object]:
    """The command ``read_now``'s address, or a form, asks for: the inverse,
    read from each ``QueryDict`` given."""

    def every(key: str) -> list[str]:
        return list(
            dict.fromkeys(value.strip() for source in sources for value in source.getlist(key) if value.strip())
        )

    payload: dict[str, object] = {
        field: found
        for field, found in (("connection_refs", every("connection_ref")), ("kinds", every("kind")))
        if found
    }
    if "1" in every("every_connection"):
        payload["every_connection"] = True
    return payload


def topology_url(
    node_id: str,
    *,
    direction: str = "",
    depth: int | None = None,
    lens: str = "",
    fragment: str = "trace",
) -> str:
    """Address one topology investigation from every delivery surface."""

    topology = route_url("control_plane:topology")
    if not topology or not node_id:
        return ""
    params: dict[str, str | int] = {"focus": node_id}
    if direction:
        params["direction"] = direction
    if depth is not None:
        params["depth"] = depth
    if lens:
        params["lens"] = lens
    return with_query(topology, params, fragment=fragment)


@dataclass(frozen=True, slots=True)
class Investigation:
    """One way to look around a node: the trace a page opens and a topology read is narrowed by."""

    name: str
    label: str
    reason: str
    direction: str = ""
    depth: int | None = None


# Declared once, so the link a page follows and the read an agent calls are one trace.
INVESTIGATIONS = {
    investigation.name: investigation
    for investigation in (
        Investigation("topology", "Map neighborhood", "What this is connected to."),
        Investigation(
            "impact",
            "Impact",
            "What stops working if this does.",
            direction="inbound",
            depth=3,
        ),
    )
}


def topology_investigation_links(node_id: str) -> tuple[ActionLink, ...]:
    """The canonical read-only ways to understand an affected topology node."""

    links = tuple(
        read_link(
            investigation.name,
            investigation.label,
            topology_url(node_id, direction=investigation.direction, depth=investigation.depth),
            reason=investigation.reason,
        )
        for investigation in INVESTIGATIONS.values()
    )
    return links if all(link.url for link in links) else ()


def connection_relationship_link(spec_name: str, instance_id: str) -> ActionLink | None:
    """Focus the one derived topology node for a connection instance."""

    url = topology_url(
        Kind.CONNECTION.of(f"{spec_name}:{instance_id}"),
        fragment="map",
    )
    if not url:
        return None
    return read_link("relationships", "Show links", url, reason="What it reads, reaches and changes.")


def recommend_connection_action(
    actions: tuple[ActionLink, ...],
    *,
    unhealthy: bool,
    missing_scope_count: int,
    unknown_scope_count: int,
) -> tuple[ActionLink, ...]:
    """Mark a truthful next move without inventing provider behavior."""

    preferred = next((item for item in actions if item.name == "manage"), None)
    if preferred is None:
        preferred = next((item for item in actions if item.name == "set_up"), None)
    if preferred is None:
        return actions

    if missing_scope_count:
        label = "Review access"
        reason = ended(permissions_missing(missing_scope_count))
    elif unhealthy:
        label = "See the problem"
        reason = "The last read through this connection failed."
    elif unknown_scope_count:
        label = "Verify access"
        reason = "The service did not say what this token may do."
    else:
        return actions

    marked = _built(**{**_fields_of(preferred), "label": label, "reason": reason, "recommended": True})
    return tuple(marked if item is preferred else item for item in actions)
