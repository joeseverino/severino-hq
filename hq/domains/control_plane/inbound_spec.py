"""How a provider's events reach HQ: the route the Worker receives them on,
how it verifies them, the readings each makes due, and what each one's body
says as a fact. A provider declares its ``INBOUND`` from these.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, get_args

from hq.platform.application.labels import field_label
from hq.platform.application.tone import Phrase, words_and_tone

from .observations.contract import ObservationRecord, ObservationSpec
from .permissions import Permission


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


# The most values one fact carries over the bridge (``InboundArrival``), and
# the most characters each one holds.
FACT_VALUES = 13
FACT_TEXT = 512


@dataclass(frozen=True, slots=True)
class Text:
    """A fact's value that is an author's free text, such as a commit's
    message, at the JSON pointer ``at``: forwarded as its first line, cut to
    ``FACT_TEXT``, so its length never puts its event outside the bridge
    contract. Any other value over its bound does."""

    at: str

    def read(self, body: Any) -> str:
        """The value as the Worker forwards it, as ``line`` in its webhook.ts."""

        return pointed(body, self.at).partition("\n")[0].removesuffix("\r")[:FACT_TEXT]


@dataclass(frozen=True, slots=True)
class EventFact:
    """What one event's signed body says, as a partial of the record a read
    holds of it: HQ shows it laid over that record until the next read of
    what it is about, and never stores it in a reading. It asks for its
    event's readings only where what it says ``asks_when``.

    The Worker forwards the text at each pointer (a number or a true or false
    as its JSON text), bounded by the bridge contract, and never the body. A
    fact names the reading it is of and never a shape, so what an event says
    has no form but the one its read has.
    """

    reading: ObservationSpec
    # The reading's member it is one of, "" for the record itself.
    member: str
    # Each of the record's fields it says, by the JSON pointer its text is at;
    # one inside a field is named after it and a dot. None for an event that
    # only names what a read takes afresh.
    values: Mapping[str, str | Text]
    # Where what it is about is, such as the commit a check ran on.
    about: str
    # Where the body says when it was said, the first of them it holds; a
    # fact is ordered by it, so a body replayed later stands where it was said.
    # None for a body that gives no time: it was said as the Worker took it.
    said_at: tuple[str, ...]
    # One body as the provider sends it, which the Worker's test and HQ's
    # walk to this fact.
    example: Mapping[str, Any]
    # The record's field that holds what it is about; "" where none does.
    about_is: str = ""
    # What it says of the change and no record holds, by name: the label it added.
    beside: Mapping[str, str | Text] = field(default_factory=dict)
    # Whether what it says, each value by its name and "" for one its body
    # left empty, asks for its event's readings: where a read holds what the
    # body cannot carry and something in HQ uses it. Without one, a fact only
    # draws. ``asking`` is one body that asks, where ``example`` only draws.
    asks_when: Callable[[Mapping[str, str]], bool] | None = None
    asking: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        said = {name.partition(".")[0] for name in (*self.values, *filter(None, [self.about_is]))}
        held = set(self.record.model_fields)
        if not 0 < len(self.forwarded) <= FACT_VALUES or not said <= held or held & set(self.beside):
            raise ValueError(f"A fact names at most {FACT_VALUES} values, each field of {self.record.__name__} as one.")
        if not (self.about and self.example):
            raise ValueError("A fact says what it is about, and one body it is read from.")
        asks = [self.asks(self.read(body)["fact"]) for body in (self.example, self.asking) if body]
        if asks != ([False, True] if self.asking else [self.asks_when is not None]):
            raise ValueError(
                "A fact's asking body asks and its example draws; one that names no asking body always asks."
            )

    @property
    def record(self) -> type[ObservationRecord]:
        """The record it is a partial of, as its reading declares it."""

        held = self.reading.record
        found = _record_in(held.model_fields[self.member].annotation) if self.member else held
        if found is None:
            raise ValueError(f"{held.__name__}.{self.member} holds no record an event can be a partial of.")
        return found

    @property
    def forwarded(self) -> dict[str, str | Text]:
        """Every value the Worker forwards, by the name it arrives under."""

        return {**self.values, **self.beside}

    def told(self, fact: Mapping[str, str], about: str) -> ObservationRecord:
        """``fact``, as the Worker forwarded it, as the partial of its record
        it is: only what it says is set. A text its body left empty is told
        empty, as a run that starts again has no conclusion; a number or an
        instant left out is not told."""

        members = self.record.model_fields
        texts = {name for name in self.values if name in members and members[name].annotation is str}
        said: dict[str, Any] = {name: fact.get(name, "") for name in self.values if name in fact or name in texts}
        if self.about_is:
            said[self.about_is] = about
        for name in [name for name in said if "." in name]:
            held, _, inner = name.partition(".")
            said.setdefault(held, {})[inner] = said.pop(name)
        # What a reading's own record always names (its repository) is not an event's to say.
        unsaid = {name: "" for name, each in members.items() if each.is_required() and name not in said}
        read = self.record.model_validate(unsaid | said)
        return self.record.model_construct(set(said), **{name: getattr(read, name) for name in said})

    def asks(self, fact: Mapping[str, Any]) -> bool:
        """Whether ``fact``, as the Worker forwarded it, asks for its event's readings."""

        return self.asks_when is not None and self.asks_when({name: fact.get(name, "") for name in self.forwarded})

    def read(self, body: Any) -> dict[str, Any]:
        """What the Worker forwards of ``body``: the text at each pointer, a
        value the body leaves empty left out, as ``told`` in its index.ts."""

        return {
            "about": pointed(body, self.about),
            "said_at": next((said for path in self.said_at if (said := pointed(body, path))), ""),
            "fact": {
                field: value
                for field, at in self.forwarded.items()
                if (value := at.read(body) if isinstance(at, Text) else pointed(body, at))
            },
        }


def _record_in(annotation: Any) -> type[ObservationRecord] | None:
    """The record a field's type holds: itself, or one of a list or an optional."""

    if isinstance(annotation, type) and issubclass(annotation, ObservationRecord):
        return annotation
    return next(filter(None, map(_record_in, get_args(annotation))), None)


def pointed(body: Any, path: str) -> str:
    """The text at an RFC 6901 pointer into ``body``, a whole number or a
    true or false as its JSON text, "" where there is none, as ``scalar``
    in the Worker's webhook.ts reads it."""

    node = body
    for token in path.split("/")[1:]:
        node = node.get(token.replace("~1", "/").replace("~0", "~")) if isinstance(node, Mapping) else None
    if isinstance(node, bool):
        return "true" if node else "false"
    return str(node) if isinstance(node, str | int) else ""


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
    # What an event's fact starts beside its reads, by the event as ``events``
    # names it: handed its subject, what the fact is about, the fact and when it was said.
    starts: Mapping[str, Callable[[str, str, Mapping[str, str], datetime], None]] = field(default_factory=dict)
    # A reading only some of its events change, by its kind: whether one with
    # this name, subject and fact does, whatever else its fact asks.
    where: Mapping[str, Callable[[str, str, Mapping[str, str]], bool]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.events or not all(self.events.values()):
            raise ValueError("An inbound declaration names each event's readings.")
        if set(self.named) != set(self.events) or not all(self.named.values()):
            raise ValueError("An inbound declaration words each event it takes, and only those.")
        if not set(self.facts) <= set(self.events) or (self.facts and not self.path):
            raise ValueError("A fact is a declared event's, read from a body the Worker receives.")
        if not set(self.starts) <= set(self.facts):
            raise ValueError("An inbound declaration starts work on a fact it reads.")
        if not {*self.complete, *self.where} <= {kind for kinds in self.events.values() for kind in kinds}:
            raise ValueError("An inbound declaration says more only of readings its events name.")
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
        action = event.removeprefix(entry).removeprefix(".").replace("_", " ")
        return Phrase(f"{words} {action}" if action else words, tone)

    def reads(self, event: str, subject: str = "", fact: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        """The readings ``event`` of ``subject`` makes due; none for one HQ
        does not take, or one with a fact, which only draws unless what
        ``fact`` says asks. One whose body told no fact draws nothing, so it
        asks. A reading ``where`` holds is due by that alone."""

        if not (entry := self.declared(event)):
            return ()
        told, said = self.facts.get(entry), fact or {}
        asks = told is None or not said or told.asks(said)
        return tuple(
            kind
            for kind in self.events[entry]
            if (self.where[kind](entry, subject, said) if kind in self.where else asks)
        )

    def settles(self, event: str, subject: str) -> bool:
        """Whether what HQ last read of ``subject`` already holds all ``event`` can change."""

        held = self.settled.get(self.declared(event))
        return held is not None and held(subject)
