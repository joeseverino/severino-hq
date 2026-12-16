"""What a provider declaration is made of, and nothing that declares one,
so a provider imports its vocabulary without the registry in
``control_plane.providers`` that collects and derives from it.
"""

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from functools import cache
from typing import Annotated, Any, Literal, NamedTuple, get_args, get_type_hints

from django.urls import NoReverseMatch
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from hq.platform.application.command_fields import NonEmpty, Reason, checked, names_of
from hq.platform.application.contracts import Closed
from hq.platform.application.json_schemas import json_schema
from hq.platform.application.labels import Listed, capfirst, dotted, field_label, plural
from hq.platform.application.moments import expiry_words, moment, when_day
from hq.platform.application.record_errors import Sentence, worded
from hq.platform.application.routes import reverse
from hq.platform.application.tone import Phrase, words_and_tone

from .credential_spec import Grants, Minter
from .glance_shapes import GlanceObservation
from .names import in_zone
from .observations.contract import ReadingPart, ServiceFacet
from .permissions import Permission

logger = logging.getLogger("severino.providers")


@cache
def connection_fields(spec_type: type) -> frozenset[str]:
    """The fields of ``spec_type`` that name a connection: which one HQ
    reaches the thing through, never a fact of the thing itself."""

    hints = get_type_hints(spec_type, include_extras=True)
    return frozenset(
        name
        for name, hint in hints.items()
        if (names := names_of(hint)) is not None and names.resource == "connections"
    )


@cache
def adapter(spec_type: Any) -> TypeAdapter[Any]:
    """The validator for one spec type, built once: a type's schema never changes."""

    return TypeAdapter(spec_type)


class ReadoutRow(NamedTuple):
    """One line of a provider's readout: what HQ asks beside what was last
    read, either blank, and the spec fields it says, which a page drawing it
    leaves out of its settings."""

    label: str
    desired: str
    observed: str
    covers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SharedValue:
    """One value the controller checks as HQ does: a pattern, a bound, a default.

    The module that owns the value declares it in ``SHARED`` and uses the same
    type in its own models. The bridge contract carries it under ``name``, and
    the controller reads it from there, so the text exists once.
    """

    name: str
    # A pydantic model, an annotated type, or the names of an enumeration.
    schema: Any
    description: str
    # "serialization" for what HQ sends (every field present), "validation"
    # for what HQ is sent (a field with a default may be absent).
    mode: Literal["validation", "serialization"] = "serialization"
    # Properties that are another shared value, by that value's name.
    refs: tuple[tuple[str, str], ...] = ()
    # The controller's constant for each value of an enumeration whose values
    # are not names.
    varnames: tuple[str, ...] = ()


# A setting's name, as a vault item's projection states it.
SETTING_NAME = r"^[A-Z][A-Z0-9_]*$"


@dataclass(frozen=True, slots=True)
class Setting:
    """One setting of a connection, and where its vault item holds it.

    Exactly one of ``item_field`` (a built-in field's stable id), ``label`` (a
    custom field's label) and ``url`` (the item's URL at that index) says
    where. ``concealed`` marks a custom field that holds a key. ``holds`` is
    the sentence a setup guide says of a custom field's value.
    """

    name: str
    item_field: str = ""
    label: str = ""
    url: int | None = None
    optional: bool = False
    concealed: bool = False
    holds: str = ""

    @property
    def secret(self) -> bool:
        """A value no log, report or page may carry: a credential, password or concealed field's."""

        return self.concealed or self.item_field in {"credential", "password"}

    def __post_init__(self) -> None:
        if not re.fullmatch(SETTING_NAME, self.name):
            raise ValueError(f"{self.name!r} is not a setting name.")
        if sum((bool(self.item_field), bool(self.label), self.url is not None)) != 1:
            raise ValueError(f"{self.name} comes from exactly one place on its item.")


@dataclass(frozen=True, slots=True)
class ConnectionShape:
    """The settings one kind of credential arrives as: a login, an API token.

    A vault item names its shape. The renderer projects the item into these
    settings, and the controller is handed them as one typed value.
    ``default_provider`` is the provider of an item that names none; without
    it, such an item is for the provider its ``env_prefix`` spells.
    """

    name: str
    settings: tuple[Setting, ...]
    default_provider: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.name):
            raise ValueError(f"{self.name!r} is not a shape name.")
        names = [setting.name for setting in self.settings]
        if not names or len(names) != len(set(names)):
            raise ValueError(f"{self.name} declares settings with unique names.")
        if set(names) & ENVELOPE_SETTINGS:
            raise ValueError(f"{self.name} declares a setting every connection already has.")


# What every connection states about itself, whatever its shape.
ENVELOPE_SETTINGS = frozenset({"CONNECTION_REF", "MANAGES", "PROVIDER"})


@dataclass(frozen=True, slots=True)
class Observes:
    """What a connection is carried for when it reconciles nothing.

    Every other ability derives from a resource kind, the record of why a
    credential is held. A connection that only reads has none, and without this
    shows on the connections page as a credential nobody can account for. The
    effect is always a read: changing state needs a kind, which reconcile keys on.
    """

    name: str
    label: str
    summary: str
    subject_resource: str
    # The permissions a scoped credential needs for it.
    requires: tuple[Permission, ...] = ()


@dataclass(frozen=True, slots=True)
class ConnectionKind:
    """One connection provider: its name on the page, and how its credential is held."""

    label: str
    # The controller reports that a credential reached its endpoint, never what
    # it may do, so the only honest least-privilege statement is the one the
    # provider's credential model permits: a scoped provider issues narrow
    # tokens whose grants HQ could verify; a coarse one, a login or an admin
    # token that is the whole account.
    credential: Literal["scoped", "coarse"]
    # The settings its credential arrives as.
    shape: ConnectionShape
    # What to create at the provider for it, in one sentence that says where,
    # and the provider's own page on it. The Connections page walks a new
    # connection through from these.
    create: str = ""
    create_url: str = ""
    # Permissions a scoped credential needs to change what HQ manages through
    # it, beside the reads its readings declare (``observer_permissions``).
    writes: tuple[Permission, ...] = ()
    # What connecting it gives the owner, in one line of his own words: the
    # Connections page offers it by this, never by the names of its kinds.
    gives: str = ""
    # Whether its connection logs in to one machine. HQ holds one per machine,
    # so every record read through it names its connection; and the machine
    # counts logins, so only the sweep's own clock reads through it, carrying
    # a recent probe between.
    logs_in: bool = False
    # How a replacement credential is minted, where a task mints one.
    minter: Minter | None = None
    # What the credential is granted, where it is granted rather than minted.
    grants: Grants | None = None
    # What it is carried for beside the kinds it reconciles.
    observes: tuple[Observes, ...] = ()
    # The event channel its credential opens, as ``InboundSource`` names it.
    # No probe reads it, so that channel's heartbeat proves it works.
    hears: Literal["", "worker", "local"] = ""


@dataclass(frozen=True, slots=True)
class SignatureScheme:
    """How a provider proves the request that carries an event is its own, as
    the Worker checks it before anything else is read (``worker/src/verify.ts``).

    An ``hmac`` signature is an HMAC-SHA256 in hex, keyed by the route's
    secret, in a header of comma-separated ``key=value`` parts. A
    ``shared-secret`` header holds the route's secret itself: it proves who
    sent the request and signs nothing, so its body and a request replayed
    are taken as any event is, as a name that asks a read.
    """

    header: str
    # The part that holds a digest. Several are any one matching, as a sender
    # rotating its secret signs with both.
    digest: str = ""
    # The part that holds the Unix time it was signed at, which is then
    # signed too, as ``<time>.<body>``; none signs the body alone.
    timestamp: str = ""
    # How far that time may be from the Worker's clock before the request is
    # refused as a replay.
    window_seconds: int = 0
    form: Literal["hmac", "shared-secret"] = "hmac"

    def __post_init__(self) -> None:
        if self.form == "shared-secret":
            if not self.header or self.digest or self.timestamp or self.window_seconds:
                raise ValueError("A shared secret names its header alone.")
        elif not (self.header and self.digest) or bool(self.timestamp) != (self.window_seconds > 0):
            raise ValueError("A signature names its header and digest, and a signed time with its window.")

    @property
    def proof(self) -> str:
        """What a request presents to be taken, in a word."""

        return "secret" if self.form == "shared-secret" else "signature"


@dataclass(frozen=True, slots=True)
class EventFact:
    """What one event's signed body says, which HQ shows as told until the
    next read of what it is about, and never stores in a reading. What it
    says asks for its event's readings only where ``asks_when`` names it, or
    always where it ``narrows``.

    The Worker forwards the text at each pointer, bounded by the bridge
    contract, and never the body. ``shape`` is what HQ reads the values as.
    """

    shape: type[BaseModel]
    # Each of the shape's fields, by the JSON pointer its text is at.
    values: Mapping[str, str]
    # Where what it is about is, such as the commit a check ran on.
    about: str
    # Where the body says when it was said, the first of them it holds; a
    # fact is ordered by it, so a body replayed later stands where it was said.
    said_at: tuple[str, ...]
    # One body as the provider sends it, which the Worker's test and HQ's
    # walk to this fact.
    example: Mapping[str, Any]
    # The values, by field, a fact asks for its event's readings at, each
    # field one of its own; with none, a fact only draws. ``asking`` is one
    # body that asks, as ``example`` is one that draws.
    asks_when: Mapping[str, frozenset[str]] = field(default_factory=dict)
    asking: Mapping[str, Any] = field(default_factory=dict)
    # Whether its event asks whatever it says, what it is about naming the
    # part a read takes afresh; one that names nothing it is about keeps none.
    narrows: bool = False

    def __post_init__(self) -> None:
        if not self.values or not set(self.values) <= set(self.shape.model_fields):
            raise ValueError(f"A fact names its values by the fields of {self.shape.__name__}.")
        if not (self.about and self.said_at and self.example):
            raise ValueError("A fact says what it is about, when it was said, and one body it is read from.")
        drawn = self.narrows or not self.asks(self.read(self.example)["fact"])
        asking = self.asks(self.read(self.asking)["fact"]) if self.asking else not self.asks_when
        if not set(self.asks_when) <= set(self.values) or not drawn or not asking:
            raise ValueError("A fact asks only at values it reads; its example draws, and its asking body asks.")

    def asks(self, fact: Mapping[str, Any]) -> bool:
        """Whether ``fact``, as the Worker forwarded it, asks for its event's readings."""

        return self.narrows or (bool(self.asks_when) and all(fact.get(n) in said for n, said in self.asks_when.items()))

    def read(self, body: Any) -> dict[str, Any]:
        """What the Worker forwards of ``body``: the text at each pointer, a
        value the body leaves empty left out, as ``told`` in its index.ts."""

        return {
            "about": pointed(body, self.about),
            "said_at": next((said for path in self.said_at if (said := pointed(body, path))), ""),
            "fact": {field: value for field, path in self.values.items() if (value := pointed(body, path))},
        }


def pointed(body: Any, path: str) -> str:
    """The text at an RFC 6901 pointer into ``body``, "" where there is none,
    as ``text(pointer(...))`` in the Worker's index.ts reads it."""

    node = body
    for token in path.split("/")[1:]:
        node = node.get(token.replace("~1", "/").replace("~0", "~")) if isinstance(node, Mapping) else None
    return node if isinstance(node, str) else ""


class Sender(StrEnum):
    """Where a provider's sender runs, and so which copy of the events Worker
    serves its route: Cloudflare's, for one on the internet, or the one on
    HQ's own host in workerd, for one beside HQ, whose requests never leave
    the host."""

    REMOTE = "remote"
    HOST = "host"


# What a back-channel logout arrives as: its token, which HQ verifies itself.
LOGOUT_ARRIVAL = "backchannel_logout"


@dataclass(frozen=True, slots=True)
class InboundSpec:
    """The events one provider tells HQ of, and the readings each makes due.

    An event carries no truth: HQ asks for the readings it names and reads
    them with its own credentials (``application.inbound``); what an event's
    fact says is shown as told, never stored as read. The route's fields say
    how the Worker receives and verifies the provider's request; a source
    that reports over the bridge alone (HQ's own host jobs) has none.
    """

    # Each event by the provider's name for it, or that name and the
    # payload's action joined by a dot where one action differs from the
    # rest; the readings it makes due.
    events: Mapping[str, tuple[str, ...]]
    path: str = ""
    # Which copy of the Worker serves the route.
    sender: Sender = Sender.REMOTE
    # Where the provider posts an OpenID back-channel logout token, served by
    # the Worker that serves ``path``: it forwards the token whole as a
    # LOGOUT_ARRIVAL, and HQ verifies it as its logout view does.
    logout_path: str = ""
    scheme: SignatureScheme | None = None
    # Where a batched body's JSON array of events is, each read on its own:
    # an RFC 6901 pointer, "" for a body that is the array; None for a body
    # that is one event.
    batch_pointer: str | None = None
    # What names the delivery, which a repeat keeps: a JSON pointer into the
    # event, for a sender that names each event of a batch it may send again
    # in another envelope, else a header. Without either, an event is named
    # by the body's SHA-256 and its place in the body, so a body sent again
    # is the event already stored.
    delivery_header: str = ""
    delivery_pointer: str = ""
    # Whether the sender resends a refused request until it is taken, so a
    # refusal holds back every event after it: an event outside the bridge
    # contract is then sent by its names alone, as an event HQ does not take,
    # never refused.
    resends_refused: bool = False
    # Where the event's name is: a header, or a JSON pointer into the event.
    event_header: str = ""
    event_pointer: str = ""
    # The name an event with nothing at ``event_pointer`` is given, where the
    # provider sends one: Cloudflare's test message carries no alert type.
    unnamed_event: str = ""
    # JSON pointers into the event.
    action_pointer: str = ""
    subject_pointer: str = ""
    # The Worker secret the signature is checked with.
    secret_binding: str = ""
    # The largest body the provider sends, so the Worker refuses a larger one
    # by its Content-Length before reading it.
    max_body_bytes: int = 0
    # What the provider's app must hold to be sent these events.
    requires: tuple[Permission, ...] = ()
    # The readings these events keep current, so while the channel is heard a
    # sweep reads them only as a backstop (``inbound_events.covers``). One that
    # can change with no event (another machine's, a delivery that failed) is
    # left out.
    complete: tuple[str, ...] = ()
    # What an event's body says, by the event as ``events`` names it.
    facts: Mapping[str, EventFact] = field(default_factory=dict)
    # An event's subject as a person reads it, from the provider's own name
    # for it, which matching and asking keep.
    worded: Callable[[str], str] = str
    # Each event in words, by the provider's name for it: what a page
    # heads it by, the name beneath. Words that report something amiss are a
    # ``Phrase`` in the tone of what they report, which every row of it takes.
    named: Mapping[str, str] = field(default_factory=dict)
    # Whether an event's subject, as HQ last read it, already holds all the
    # event can change, by the event as ``events`` names it: one that does is
    # stored and makes nothing due.
    settled: Mapping[str, Callable[[str], bool]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.events or not all(self.events.values()):
            raise ValueError("An inbound declaration names each event's readings.")
        if set(self.named) != set(self.events) or not all(self.named.values()):
            raise ValueError("An inbound declaration words each event it takes, and only those.")
        if not set(self.facts) <= set(self.events) or (self.facts and not self.path):
            raise ValueError("A fact is a declared event's, read from a body the Worker receives.")
        if not set(self.complete) <= {kind for kinds in self.events.values() for kind in kinds}:
            raise ValueError("An inbound declaration is complete only for readings its events name.")
        named = (self.event_header, self.event_pointer)
        route = (self.path, self.scheme, self.secret_binding, self.max_body_bytes)
        if any((*route, *named)) and not (all(route) and sum(map(bool, named)) == 1):
            raise ValueError(
                f"The route {self.path!r} names its scheme, its secret, its largest body and where an event's name is."
            )
        if self.unnamed_event and not self.event_pointer:
            raise ValueError("Only an event named in its body can arrive with no name.")
        if self.logout_path and (not self.path or self.logout_path == self.path):
            raise ValueError("A logout route is a second route of a provider the Worker already serves.")

    def declared(self, event: str) -> str:
        """The entry ``event`` is taken by: its own, else its name's before
        the action, which follows the last dot; "" for one HQ does not take."""

        name = event if event in self.events else event.rpartition(".")[0]
        return name if name in self.events else ""

    def said(self, event: str) -> str:
        """``event`` in words, its action after them, in the tone its
        words carry; its name as words for one HQ does not take."""

        if self.logout_path and event == LOGOUT_ARRIVAL:
            return "Sign-out"
        if not (entry := self.declared(event)):
            return field_label(event)
        words, tone = words_and_tone(self.named[entry])
        return Phrase(f"{words} {event.removeprefix(entry + '.')}" if entry != event else words, tone)

    def reads(self, event: str, fact: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        """The readings ``event`` makes due; none for one HQ does not take,
        or one with a fact, which only draws unless what ``fact`` says asks."""

        told = self.facts.get(entry := self.declared(event))
        return self.events[entry] if entry and (told is None or told.asks(fact or {})) else ()

    def settles(self, event: str, subject: str) -> bool:
        """Whether what HQ last read of ``subject`` already holds all ``event`` can change."""

        held = self.settled.get(self.declared(event))
        return held is not None and held(subject)


class ProviderModel(Closed):
    model_config = ConfigDict(frozen=True)

    # ``after`` because a ``before`` validator is not allowed on a
    # discriminated union's discriminator, and this one matches every field.
    @field_validator("*", mode="after")
    @classmethod
    @checked
    def _settle_line_endings(cls, value: Any) -> Any:
        """Store one newline, whatever the browser sent: a textarea submits
        CRLF and every provider returns LF, so a saved field would never equal
        what is read back."""

        if isinstance(value, str) and "\r" in value:
            return value.replace("\r\n", "\n").replace("\r", "\n")
        return value


_INTERVAL_FITS = Reason("verification_interval", "must check no less often than its timeout")
_LOCKED_AUTOMATIC = Reason("locked_automatic", "is locked, so it is never automatic")
_LOCKED_REASON = Reason("locked_reason", "is locked, so it needs a reason")


class ControllerVerification(ProviderModel):
    timeout_seconds: int = Field(ge=30, le=600)
    interval_seconds: int = Field(ge=1, le=30)

    @model_validator(mode="after")
    @checked
    def interval_fits_timeout(self) -> ControllerVerification:
        if self.interval_seconds > self.timeout_seconds:
            raise _INTERVAL_FITS.refused()
        return self


class ControllerActionPolicy(ProviderModel):
    mode: Literal["apply", "locked"]
    automatic: bool = False
    reason: Sentence = worded("")
    verification: ControllerVerification | None = None

    def why_locked(self) -> Sentence:
        """Why the controller may not run this, as a refusal says it."""

        return self.reason or worded("HQ cannot run this action.")

    @model_validator(mode="after")
    @checked
    def validate_mode(self) -> ControllerActionPolicy:
        if self.mode == "locked" and self.automatic:
            raise _LOCKED_AUTOMATIC.refused()
        if self.mode == "locked" and not self.reason:
            raise _LOCKED_REASON.refused()
        return self


class ControllerProviderCapability(ProviderModel):
    actions: Annotated[dict[str, ControllerActionPolicy], NonEmpty()]


class ControllerCapabilityRegistry(ProviderModel):
    schema_version: Literal[1]
    capabilities: dict[str, ControllerProviderCapability]


SHARED = (
    SharedValue(
        "Verification",
        ControllerVerification,
        "How long the controller keeps checking that an applied change is actually served, "
        "declared by the action it belongs to.",
    ),
    SharedValue(
        "GlanceObservation",
        GlanceObservation,
        "One dashboard panel the controller read (record_dashboard_observations), carrying the as_of "
        "of the plan it answers. Numbers, instants and states only: HQ words them.",
        mode="validation",
        refs=(("panel_id", "GlancePanelID"),),
    ),
    SharedValue(
        "SettingName",
        Annotated[str, Field(pattern=SETTING_NAME)],
        "A setting's name, as a vault item's projection states it.",
    ),
)


def applies(*, automatic: bool = False, verification: ControllerVerification | None = None) -> ControllerActionPolicy:
    """The controller may run this action."""

    return ControllerActionPolicy(mode="apply", automatic=automatic, verification=verification)


def locked(reason: Sentence) -> ControllerActionPolicy:
    """The controller may not run this action, and this is why.

    The reason is shown to whoever pressed the button, so it says what is true
    rather than that a policy said no.
    """

    return ControllerActionPolicy(mode="locked", reason=reason)


def origin_is_authoritative(provider: ProviderSpec) -> bool:
    """Whether this provider's origin says where a request is *finally* served.

    One that also answers for a name states where the name points (for a proxied
    name, the proxy); one that only routes states where the request ends up, and
    only that answers "what serves this". Stated once, because the service catalog
    and the machine board both rank origins and must agree.
    """

    return provider.answers is None


# Each facet a service is assembled from, with its column's label, in
# ``ServiceFacet``'s order; a facet without a label fails as this loads.
_FACET_LABELS: dict[ServiceFacet, str] = {
    "runtime": "Container",
    "dns": "DNS",
    "proxy": "Proxy",
    "certificate": "Certificate",
}
SERVICE_FACETS: tuple[tuple[ServiceFacet, str], ...] = tuple(
    (facet, _FACET_LABELS[facet]) for facet in get_args(ServiceFacet)
)


@dataclass(frozen=True, slots=True)
class NameContext:
    """What HQ already knows about a hostname, offered to the next question,
    so a form neither asks again nor proposes a failure (a Let's Encrypt
    certificate for a name in no public zone). Every field defaults.
    """

    hostname: str = ""
    # Zones a connected credential can actually edit, as the controller last
    # reported them. Empty means nothing has swept, not that nothing is
    # reachable, so an empty tuple must never be read as a prohibition.
    public_zones: tuple[str, ...] = ()
    swept: bool = False
    # Where this name is already served, as "host:port", declared or observed.
    # The host half is whatever the provider calls the machine, which for a
    # route can be the machine's name rather than an address.
    origin: str = ""
    # The same place, as something on the network can actually reach it. A
    # proxy seeded with a machine name is seeded with something nginx cannot
    # resolve, which is a worse answer than an empty box: it looks considered.
    origin_address: str = ""
    # Resource keys of certificates that already cover this name.
    certificates: tuple[str, ...] = ()

    @property
    def public_zone(self) -> str:
        """The reported zone this name falls in, if one does.

        Suffix-matched on label boundaries: "notexample.com" is not in
        "example.com", and a check on plain string endings says it is.
        """

        return next((zone for zone in self.public_zones if in_zone(self.hostname, zone)), "")


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    kind: str
    # What this is called in a sentence, and what it does in one line. Both are
    # read by people: "adguard.rewrite" is the identifier, not the name, and a
    # page that offers it as a choice has to say what choosing it means.
    summary: str
    spec_type: type[ProviderModel]
    resolved_type: type | None = None
    resolver: Callable[[dict[str, Any], ProviderResolutionContext], dict[str, Any]] | None = None
    destructive: bool = False
    public_effect: bool = False
    # Keyword-only, so it binds no positional argument and every kind names
    # itself: nothing words a kind from its identifier.
    label: str = field(kw_only=True)
    # Many of them, where adding a letter to ``label`` does not say it.
    label_plural: str = ""

    # ----- Service participation ---------------------------------------------
    #
    # A service is a hostname and everything that has to be true for it to
    # answer. A provider joins that view by naming the facet it supplies and
    # saying how to read the hostnames out of a *resolved* spec. A provider that
    # names neither simply does not appear there, so nothing needs an exclusion
    # list to keep it out.
    facet: ServiceFacet | Literal[""] = ""
    hostnames: Callable[[dict[str, Any]], tuple[str, ...]] | None = None
    # Whether this provider *covers* hostnames rather than declaring them.
    # Declaring brings a service into existence: something has to name it
    # before it is a thing at all. Covering answers for a set that may include
    # wildcards, so it attaches to services declared elsewhere and never invents
    # one: treated as a declaration, a wildcard certificate would conjure a
    # service literally called "*.example.com".
    covers: bool = False
    # Where a request for these hostnames is finally served, as "host:port".
    # Only an ingress provider has one.
    origin: Callable[[dict[str, Any]], str] | None = None
    # The inverse of ``hostnames``: the spec fields that follow from being told
    # a hostname. Onboarding a service asks for the name once and seeds every
    # provider that declares a facet for it, so the operator types it once
    # rather than once per resource, and a provider added later joins that
    # flow by saying which of its fields the name fills in.
    seed: Callable[[NameContext], dict[str, Any]] | None = None
    # Some resources are not complete without material the operator has to
    # supply: an uploaded certificate is only a name and a list of targets
    # until the certificate itself arrives. The capability that takes it, whose
    # page a create goes straight on to, so making one is one path.
    material_capability: str = ""
    # Fields that are routine tuning rather than part of the question being
    # asked. Split on required-ness instead, a spec whose validity comes from a
    # cross-field rule has no required fields at all, and its form rendered
    # empty. Required-ness describes the model; this describes the conversation,
    # and only the provider knows which of its own knobs are which.
    advanced_fields: tuple[str, ...] = ()
    # Fields that say what a record is, where another value is another record
    # (the domain HQ tracks): a kind whose every field is one offers no edit
    # (``editable``).
    fixed_fields: tuple[str, ...] = ()
    # What changing a field actually causes, as ``((field, sentence), ...)``.
    # Saving a new name onto a certificate is not "saving": HQ notices the
    # deployed certificate no longer covers what is declared and re-issues it
    # within the minute. The page that takes the edit is the only place that
    # can say so beforehand, and a provider is the only thing that knows.
    change_effects: tuple[tuple[str, str], ...] = ()
    # What a change from one declaration of this kind to another does, in the
    # words a person reads first (what it opens, a check it drops), or "" when
    # nothing needs saying ahead of the field-by-field change. It heads that
    # change wherever a held request is shown.
    change_words: Callable[[Mapping[str, Any], Mapping[str, Any]], str] | None = None
    # Fields that are optional to the model but unanswerable-by-default when
    # the record does not exist yet. An NPM proxy keeps whatever certificate it
    # already has when this is blank, which is a sensible default for an edit
    # and a guaranteed failure on create: the reconciler refuses to create an
    # HTTPS host with no certificate to bind, a minute later, in a job result.
    required_on_create: tuple[str, ...] = ()
    # Fields the provider structurally cannot report back, so a sweep must not
    # be read as disagreeing about them.
    #
    # ``_from_record`` serves two callers with opposite readings of a blank. To
    # adoption it means "say nothing and keep what is there"; to the drift
    # comparison it means "the live record says empty". An NPM proxy host is
    # the case: NPM holds a numeric certificate id, not an HQ resource key.
    unobservable_fields: tuple[str, ...] = ()
    # Fields whose live value is the thing's own account of how far it is from
    # what the setting asks: a sentence it wrote, not a setting someone
    # changed. A difference in one is a problem said in those words. It is
    # never "changed outside HQ", so nothing offers to keep or restore a side.
    reported_fields: tuple[str, ...] = ()
    # Fields of a swept record its observation keeps beside the spec the
    # record reproduces (``providers.observation``), for a reader the spec
    # cannot answer. Every other field of the record stays in the sweep's.
    observed_fields: tuple[str, ...] = ()
    # The field of a swept record that is the provider's own id for it, which
    # its observation keeps too. A record whose id a declaration's observation
    # holds is that declaration's whatever either value says now, so a sweep
    # read before a change applied is never taken on as a second record.
    provider_id: str = ""
    # Why nothing sweeps this kind, said exactly where ``_from_record`` is
    # unset (``sweeps``): a sentence rather than a boolean, since "nothing can
    # reach it" and "no collector has been written yet" are different states.
    unobserved_reason: str = ""
    # For a kind no sweep reads, the type its apply reports as its status,
    # the one ``ManagedResource.status`` is read through (``providers.reported``).
    status_type: type[ProviderModel] | None = None
    # For a kind no sweep reads, how often the controller's reconcile reads
    # again what it applied, where something outside HQ moves it (a
    # certificate's installs, and so what each serves). None: only HQ's own
    # change moves it, so its last apply holds until the next.
    rechecked_every: timedelta | None = None
    # Why removing this declaration is not offered, or "" when it is.
    #
    # Removal queues a controller delete unless the provider is
    # `declaration_only`, so a kind whose controller implements no delete has
    # declarations that cannot be removed. Stated here rather than discovered
    # at the point somebody tries.
    removal_gap: str = ""
    # Why a record a sweep found is never taken on, or "" when it may be.
    #
    # For a kind whose found records belong to something HQ reads and does not
    # write. They are shown as observed, and neither a sweep nor a person
    # adopts one.
    adoption_gap: Sentence = worded("")
    # The page a resource of this kind lives on, when it has one of its own;
    # "" leaves it on its record's page.
    home: Callable[[Any], str] | None = None
    # Whether the source HQ derives this kind's records from names this one
    # now: HQ writes such a record from its source, so no person edits or
    # removes it by hand, and one the source has dropped is retired. Asked of
    # the source each time, never stored. Unset: no source derives them.
    sourced: Callable[[Any], bool] | None = None
    # The provider console page for a swept record, built only from ids the
    # record stores. Blank when the record lacks them.
    console: Callable[[dict[str, Any]], str] | None = None
    # What a record's own page calls that link, as a button. Blank: no button.
    console_label: str = ""
    # Whether a record puts its provider in front of the names it carries: a
    # proxied Cloudflare record. A reading whose ``fronted_by`` names this kind
    # applies to a name only where this says so.
    fronts: Callable[[dict[str, Any]], bool] | None = None
    # What decides whether two records of this kind on one name replace each
    # other: they do when this answers the same. A name's A and AAAA records sit
    # side by side (dual stack), so a DNS kind answers its record type or
    # address family. Unset: one record of the kind per name.
    slot: Callable[[dict[str, Any]], str] | None = None
    # From an observed record: the source policy it applies to its names, as a
    # ``provider_adapters.contracts.IngressPolicy``.
    ingress_policy: Callable[[dict[str, Any]], Any] | None = None
    # From an observed record: the certificate it serves its names with, as a
    # ``provider_adapters.contracts.ServedCertificate``, or None.
    served_certificate: Callable[[dict[str, Any]], Any] | None = None
    # Headers a proxy of this kind adds to corroborate the forwarded client
    # and scheme, in that order.
    forwarding_headers: tuple[str, str] | tuple[()] = ()
    # The spec field holding the largest request body a proxy of this kind
    # lets through, in MiB, 0 for the proxy's own limit. A proxy serving HQ
    # is held to the largest request HQ takes (``findings.proxy``).
    body_limit: str = ""
    # The certificate declaration an ingress serves its names with, by
    # resource key, or "" when it names none. A covering certificate applies
    # to a name only where the ingress that serves it names that certificate.
    certificate: Callable[[dict[str, Any]], str] | None = None
    # One record shaped exactly as this provider's sweep reports them, for the
    # contract tests to rebuild a spec from. It lives beside the provider
    # because a list the tests keep is a list that goes stale.
    sample_record: dict[str, Any] | None = None
    # Whether a sweep may take on a record it found without asking. None: every
    # record, the default for any kind whose records only exist because a
    # connection HQ was given created them. A kind that can also see things
    # nobody declared anywhere says which of its records are safe to adopt.
    adopts: Callable[[dict[str, Any]], bool] | None = None
    # Where a sweep lists every record of this kind, the part of the estate a
    # declaration is listed in (its machine), or None for one kept when it is
    # missing. A declaration a complete listing of its part no longer holds is
    # gone, and is forgotten (``inventory.retire_departed``). None: a record
    # missing from a listing is not known to be gone.
    listed_whole: Callable[[dict[str, Any]], str | None] | None = None
    # What sorts of connection stand behind this, matching what the controller
    # calls them. This is the join between a declaration and the credentials
    # that would carry it out: it tells a form which connections to offer, and
    # the connections page what each one is for.
    #
    # Plural because one resource can need two unrelated credentials: a managed
    # certificate is issued through a Cloudflare token and installed over SSH.
    connection_providers: tuple[str, ...] = ()
    # The connection whose account issues what it holds, such as a certificate
    # authority. Its controller uses the one it holds for every record of the
    # kind, so no record names it and no manages switch gates it.
    issued_by: str = ""
    # Whether it acts on the machine its controller runs on, through hq-host's
    # socket there, with no connection between: root's socket checks what it
    # is asked against the release's own set, so no manages switch gates it.
    # A kind HQ may act on names connection providers, this, or ``enrolled``,
    # exactly one.
    controller_machine: bool = False
    # Whether it acts through a key its controller generated and keeps, whose
    # public half the operator registered at the provider by hand, with no
    # connection between: the key is the credential, and no secret exists.
    enrolled: bool = False
    # Why this provider cannot supply a given name, or "" when it can: a
    # `.home.arpa` name cannot get a Let's Encrypt certificate, whose DNS-01
    # challenge needs a zone a credential holds. A sentence rather than a
    # boolean, because the page says why.
    applies: Callable[[NameContext], str] | None = None
    # ``module:attribute`` returning ``{field: ((value, label), ...)}`` for the
    # fields whose valid answers are a matter of live data rather than of type.
    # A topology reference is the case that forced it: rendered from the
    # annotation alone it is a blank text box that only works if you already
    # know the exact slug to type into it, which is not a form, it is a quiz.
    #
    # Late-bound as a string, the same way domains reference their providers, so
    # this module keeps declaring and stays free of database access.
    choices: str = ""
    # Turns a record the provider already holds into the spec that would
    # reproduce it. This is what makes adoption safe: the declaration starts out
    # equal to the world, so the first reconciliation after adopting changes
    # nothing. Built from the same field set the reconciler sends, so a setting
    # HQ can express is a setting adoption captures. Read only through
    # ``record_spec``, which says when it cannot read a record.
    _from_record: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # What this resource actually does, as rows of desired beside observed,
    # since the interesting case is when they differ, and either may be blank:
    # a certificate has no authored expiry, only a found one.
    readout: Callable[[dict[str, Any], dict[str, Any]], tuple[ReadoutRow, ...]] | None = None
    # ----- Identity ----------------------------------------------------------
    # How to tell that a live record and a declaration are the same thing.
    # Unset, it is ``hostnames``, right where a name has one record (an AdGuard
    # rewrite, an NPM proxy host). A provider holding several records for one
    # name (a zone apex's TXT, CAA and MX records), or records of policy that
    # name no host, says its own, so none collapse into another or go unadopted.
    identity: Callable[[dict[str, Any]], tuple[str, ...]] | None = None
    # The real thing a record of this kind describes, as a Backstage-style
    # entity reference ``(kind, name)``: the map draws it once and attaches
    # every record standing for it. Unset: the record is a thing of its own.
    stands_for: Callable[[str, dict[str, Any]], tuple[Literal["machine", "zone", "certificate"], str]] | None = None
    # What a record of this kind is called on a page, from its settings: the
    # name it stands for, where its key is only HQ's filing of it. Left unset,
    # a record is named by its first hostname and where that leads, then by
    # its own ``name`` (``application.entity_links.record_name``).
    name: Callable[[dict[str, Any]], str] | None = None
    # A readable key to suggest when adopting. Defaults to the hostname and the
    # facet, which is meaningless for a record that has no hostname: every TXT
    # record in a zone would be offered the same empty name.
    key_hint: Callable[[dict[str, Any]], str] | None = None
    # The surface that offers creating one, when it is not the registry's own
    # "what do you want to add?" page. A public DNS record is only meaningful
    # inside a zone: offered from the generic page it has to open by asking
    # which domain, which is the one question the page it belongs on has
    # already answered. Declared here rather than excluded there, so the picker
    # never grows a hand-maintained list of the kinds it is meant to leave out.
    created_from: str = ""
    # What stops working if this particular resource is removed, in a sentence.
    # Read by the confirmation page, which otherwise asks "are you sure" about a
    # row of fields, and the honest answer to that depends entirely on which
    # row it is. Deleting one of four CAA records is housekeeping; deleting the
    # last MX record stops the domain receiving mail.
    removal_note: Callable[[dict[str, Any]], str] | None = None
    # Whether this declaration describes something HQ made at a provider, or
    # only records a responsibility HQ was given.
    #
    # Removal assumes the first, correctly for almost everything: a rewrite, a
    # proxy host and a DNS record all exist somewhere else, so forgetting the
    # row alone would abandon them. A domain is the exception. HQ did not create
    # the zone and deleting it would be absurd; being responsible for it is the
    # entire content of the declaration, so removing it is ceasing to be
    # responsible.
    declaration_only: bool = False
    # The action a record of this kind is declared only to be the target of.
    # Once the controller reports it ended, however it ended, the record goes
    # and the operation keeps its history, so a record that anchored one
    # piece of work is never listed among what HQ declares after it.
    ends_with: str = ""
    # Whether other resources resolve against this one. Saving it changes what
    # they mean without touching what they say, so their desired state has to be
    # recomputed, otherwise a certificate reports itself in sync against a
    # target that moved underneath it.
    resolution_input: bool = False
    # Whether changing this kind needs a person to agree, and not merely a
    # caller that holds the capability.
    #
    # Declared per kind rather than per capability effect. Effect says how
    # forceful an act is; it cannot say how much is standing behind the thing
    # being acted on. Reconciling a rewrite and rewriting the estate's access
    # policy are the same effect and not remotely the same event, and a rule
    # written on the effect would either wave the second one through or put a
    # decision in front of a person for every container restart: at which
    # point the decision stops being read.
    #
    # A kind flagged here holds changes asked for over any interface that is
    # not a person at a browser: a credential on its own is not enough.
    requires_approval: bool = False
    # The addresses a record makes a name resolve to, where it resolves to an
    # address at all. Declared by the provider because only it knows which of
    # its fields is the answer, and read by anything asking who can reach a
    # name, which is a property of the address rather than of the record.
    answers: Callable[[dict[str, Any]], tuple[str, ...]] | None = None
    # What this declaration holds, as ``(kind, their_field, my_field)``.
    #
    # A domain holds the records published in it, and ceasing to be responsible
    # for the domain has to release them: left behind, HQ would keep
    # reconciling records in a zone the operator had just said was not its
    # business. Which resources those are is provider knowledge, so the
    # generic forget path names no kind.
    contains: tuple[str, str, str] | None = None
    # ``module:function`` returning ``{field: {value: note}}``, which of the
    # values already in a field HQ can see without being told. A dotted path for
    # the same reason ``choices`` is one: the answer needs the database, and
    # this module must not.
    notes: str = ""
    # Whether its spec holds what people wrote (a note on a contact message)
    # rather than settings. Every generic surface (the records API and MCP,
    # the record pages, search, the audit log) shows its readout and never the
    # spec; the domain that owns the kind shows it under its own capability.
    withheld: bool = False
    # What the controller may do to this kind, and which of those it may do
    # unprompted. Declared here, beside the provider it is about.
    # HQ is the source of truth for what HQ can do; a second copy of that
    # elsewhere is a thing to keep in sync, not a contract.
    actions: Mapping[str, ControllerActionPolicy] = field(default_factory=dict)
    # The parts this kind's sweep reads through a credential other than the one
    # that lists it, or in pieces, and what each needs. A reading declares the
    # same on its ``ObservationSpec``; a part refused is stored against it.
    parts: tuple[ReadingPart, ...] = ()
    # What a scoped credential needs for the sweep's own read of it, beside
    # its parts', as a reading declares its ``requires``.
    requires: tuple[Permission, ...] = ()

    def __post_init__(self) -> None:
        if (self.covers or self.hostnames or self.origin) and not self.facet:
            raise ValueError(
                f"{self.kind!r} describes hostnames but names no part of a service, so nothing would ever read them."
            )
        if self.sweeps == bool(self.unobserved_reason):
            raise ValueError(
                f"{self.kind!r} is read back from a sweep (_from_record) or says why nothing sweeps it "
                "(unobserved_reason), exactly one."
            )
        if self.facet and self.hostnames is None:
            raise ValueError(f"{self.kind!r} supplies {self.facet!r} but says no way to read its spec's hostnames.")
        # The controller refuses a write nothing says it acts through, so an
        # action offered without one is a button that can never act.
        acts = [action for action, policy in self.actions.items() if policy.mode == "apply"]
        if acts and sum((bool(self.connection_providers), self.controller_machine, self.enrolled)) != 1:
            raise ValueError(
                f"{self.kind!r} offers {', '.join(acts)}, so it acts through connection providers "
                "(connection_providers), on its controller's machine (controller_machine) or through a key "
                "its controller holds (enrolled), exactly one."
            )
        # The form prints each effect under the field it names, and a name no
        # field has prints nowhere.
        fields = self.spec_type.model_fields
        if unknown := [name for name, _ in self.change_effects if name not in fields]:
            raise ValueError(f"{self.kind!r} says what changing {', '.join(unknown)} does, a field its spec lacks.")
        if unknown := [name for name in self.fixed_fields if name not in fields]:
            raise ValueError(f"{self.kind!r} holds {', '.join(unknown)} fixed, a field its spec lacks.")

    @property
    def kept_fields(self) -> tuple[str, ...]:
        """The fields of a swept record its observation keeps beside its spec."""

        return (*self.observed_fields, *((self.provider_id,) if self.provider_id else ()))

    @property
    def editable(self) -> bool:
        """Whether a record of this kind has a field an edit can change."""

        return bool(self.spec_type.model_fields.keys() - set(self.fixed_fields))

    @property
    def uncompared_fields(self) -> frozenset[str]:
        """The fields a read is never held to: those no sweep can report back
        (``unobservable_fields``), and each naming the connection HQ reaches
        the thing through, which HQ chooses, so a read through another one is
        never a change made outside HQ."""

        return frozenset(self.unobservable_fields) | connection_fields(self.spec_type)

    def why_not_adoptable(self) -> Sentence:
        """Why a found record of this kind is never taken on, as a refusal says it."""

        return self.adoption_gap

    def retired(self, resource: Any) -> bool:
        """Whether its source has dropped ``resource``, which stays only as the
        anchor of its history and is listed nowhere."""

        return self.sourced is not None and not self.sourced(resource)

    @property
    def many(self) -> str:
        """What many of them are called."""

        return self.label_plural or plural(self.label)

    @property
    def sweeps(self) -> bool:
        """Whether a sweep reads this kind: its swept records read back as a
        spec. The one answer to whether a declared kind is observed."""

        return self._from_record is not None

    def record_spec(self, record: Mapping[str, Any]) -> dict[str, Any] | None:
        """The spec a swept record reproduces, or None when this kind has none
        or cannot read the record.

        The one place a swept record becomes a spec. A record the provider
        cannot read is the controller's reading and the provider's model
        disagreeing, so it is logged; leaving it out of a page hides it from
        everything that reads the inventory.
        """

        if self._from_record is None:
            return None
        try:
            return self._from_record(dict(record))
        except (KeyError, TypeError, ValueError) as error:
            logger.warning(
                "A %s record from %s is one its provider cannot read: %r",
                self.kind,
                record.get("connection_ref") or "a connection",
                error,
                extra={"event": "providers.record.unreadable", "kind": self.kind},
            )
            return None

    def schema(self) -> dict[str, Any]:
        return json_schema(adapter(self.spec_type))

    def validate(self, payload: dict[str, Any]) -> Any:
        return adapter(self.spec_type).validate_python(payload)


@dataclass(frozen=True, slots=True)
class ProviderResolutionContext:
    # Every place a certificate can be installed, as HQ holds them. Passed in
    # rather than queried here so this module stays free of the database and a
    # projection resolving many resources pays for one read.
    delivery_targets: tuple[dict[str, Any], ...] = ()
    # ``(key, kinds) -> status``. Kinds rather than one kind because a proxy
    # host can be bound to a certificate HQ issued or one it was given, and it
    # names the resource without saying which it is.
    resource_status: Callable[[str, tuple[str, ...]], dict[str, Any] | None] | None = None
    # The key of the resource being resolved, where resolution depends on which
    # resource is asking: a target's name belongs to one certificate, and the
    # rest are named after themselves.
    resource_key: str = ""
    # Every Caddy route HQ declares. A route reconciles by writing the file its
    # edge imports, and that file is all of them at once, so one route's
    # contract has to carry its siblings, the way a certificate's carries every
    # place it installs.
    #
    # Called rather than passed, because resolution runs for every declaration
    # on a page and only a route asks this.
    caddy_routes: Callable[[], tuple[dict[str, Any], ...]] | None = None
    # ``connection_ref -> hostnames observed landing on that connection's
    # machine``. Passed in for the same reason the targets are: this module
    # states what a certificate installs and must not be the thing that queries
    # a sweep to find out.
    #
    # Every site that resolves a spec has to supply it, including the one that
    # fingerprints desired state, or the generation advances every time it is
    # computed.
    names_at: Callable[[str], tuple[str, ...]] | None = None


def expiry_phrase(stamp: str | datetime) -> str:
    """An expiry a person can act on, whole with its verb and tense, then its
    date: "Expires in 46 days · Sep 28", "Expired 4 days ago · Sep 28". A
    label beside it names the field ("Expiry"), never the verb again, and a
    sentence that goes on from it lowers its first letter (``lower_first``)."""

    expires = stamp if isinstance(stamp, datetime) else moment(stamp)
    if expires is None:
        return str(stamp or "")
    return str(expiry_run(expires))


def expiry_run(expires: datetime) -> Listed[str]:
    """``expiry_phrase`` as a run, for a part that draws its two parts apart."""

    return dotted(capfirst(expiry_words(expires)), when_day(expires))


def named_page(route: str, resource: Any, field: str) -> str:
    """The page named by one of a resource's own fields, or "" when it names none."""

    value = (resource.spec or {}).get(field)
    if value:
        try:
            return reverse(route, args=[value])
        except NoReverseMatch:  # noqa: S110 - a value no route takes falls back to the record's page
            pass
    return ""


def key_from(text: Any) -> str:
    """A resource key from free text: lowercase, each run of anything else one hyphen."""

    return re.sub(r"[^a-z0-9-]+", "-", str(text).lower()).strip("-")
