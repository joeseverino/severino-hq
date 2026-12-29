"""The contract every reading is registered under."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import KW_ONLY, dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, ClassVar, Literal, Self, get_args, override

from pydantic import BaseModel, ConfigDict, PlainSerializer, ValidationError, WithJsonSchema

from hq.platform.application.describe import Describe
from hq.platform.application.moments import moment
from hq.platform.application.reasons import Checked, declared_only
from hq.platform.application.tone import Phrase

from ..permissions import Permission
from .join_keys import JoinKey, is_container, joins_by


def _iso(value: datetime | None) -> str:
    return value.astimezone(UTC).isoformat() if value is not None else ""


# An instant a provider wrote: read as one when it parses, nothing when it
# does not, and stored as ISO 8601 in UTC, so every reader parses one shape and
# no record carries a provider's own spelling of a time.
Stamp = Annotated[
    datetime | None,
    Checked(moment, mode="before"),
    PlainSerializer(_iso, return_type=str),
    WithJsonSchema({"type": ["string", "null"]}),
]


def _written(value: Any) -> str:
    return str(value) if moment(value) is not None else ""


# An instant in its reader's own spelling, for one a declaration's observation
# repeats, where another spelling of the same moment would read as a change, and
# for one a reader takes as text.
Instant = Annotated[str, Checked(_written, mode="before")]


class ObservationRecord(BaseModel):
    """One observed record. Fields not named on the subclass are dropped.

    A part of a reading that was refused is never a record, nor a field of
    one: the sweep stores it beside the records as a part refusal
    (``control_plane.reading_parts``).
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    # The member naming which part of its connection it was read of, where a
    # controller reads and refuses each alone: a machine, a zone, a Worker.
    WITHIN: ClassVar[str] = "host"

    @classmethod
    @override
    def __pydantic_on_complete__(cls) -> None:
        declared_only(cls.__pydantic_core_schema__, f"Record {cls.__qualname__}")

    def over[R: ObservationRecord](self: R, held: R) -> R:
        """``held`` as this partial of it, an event's (``EventFact.told``), says it stands."""

        return held.model_copy(update={name: getattr(self, name) for name in self.model_fields_set})

    @property
    def through(self) -> str:
        """The connection that read it; blank for one that speaks for every
        connection of its provider."""

        return str(getattr(self, "connection_ref", "") or "")

    @property
    def part(self) -> str:
        """The part of its connection it is in (``WITHIN``); blank for none."""

        return str(getattr(self, self.WITHIN, "") or "")

    @property
    def in_account(self) -> str:
        """The provider account it is in, for a provider that keeps its records by account."""

        return str(getattr(self, "account_id", "") or "")

    @property
    def read(self) -> datetime | None:
        """When it was read, for a record that says so itself. An instant a
        host wrote of its own (``UnitInstant``) is text, and no read of HQ's."""

        at = getattr(self, "read_at", None)
        return at if isinstance(at, datetime) else None

    def stored(self) -> dict[str, Any]:
        """The record as its column holds it."""

        return self.model_dump(mode="json", exclude_unset=True)

    @classmethod
    def clean(cls, records: Iterable[Any]) -> tuple[list[dict[str, Any]], int]:
        """The records as the store holds them, and how many the schema refused."""

        kept, refused = cls.admit(records)
        return [record.stored() for record in kept], refused

    @classmethod
    def admit(cls, records: Iterable[Any]) -> tuple[tuple[Self, ...], int]:
        """The records the schema admits, and how many it refused."""

        kept: list[Self] = []
        refused = 0
        for record in records:
            try:
                kept.append(cls.model_validate(record))
            except ValidationError:
                refused += 1
        return tuple(kept), refused


class ProxyCertificate(ObservationRecord):
    """The certificate a proxy serves its names with: its public facts alone."""

    name: str = ""
    provider: str = ""
    not_before: Stamp = None
    expires_on: Stamp = None
    domains: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReadingPart:
    """One part a reading is read in, and the permissions that part needs."""

    name: Annotated[str, Describe("The part's name among its type's parts; empty for the whole type.")]
    label: Annotated[str, Describe("The part, in words.")]
    requires: Annotated[
        tuple[Permission, ...], Describe("The permissions reading the part needs, as the service names them.")
    ] = ()
    provider: Annotated[
        str, Describe("The service whose credential reads the part, where it is not its type's own; else empty.")
    ] = ""


# The facets a service is assembled from, in the order its columns render and a
# name is wired in: something has to run before ingress can reach it, and
# ingress before a certificate secures it. A provider names the one it supplies.
ServiceFacet = Literal["runtime", "dns", "proxy", "certificate"]


def _blank(_record: object) -> str:
    return ""


def _never(_record: object) -> datetime | None:
    return None


def _unstated(_record: object) -> int | None:
    return None


def _nowhere(_record: object, _hostname: str) -> str:
    return ""


# What a reading can supply to a subject beyond the relation it states: the
# service facets, a domain's registration, and who holds a network.
ReadingFacet = Literal[ServiceFacet, "registration", "network"]
READING_FACETS: tuple[str, ...] = get_args(ReadingFacet)
# Who takes a reading: a controller through a connection credential, HQ itself
# from a keyless public registry, HQ's playbook worker through the logins it alone holds, when HQ asks, or a run of
# an adopted playbook, which states it of each machine it ran on.
Reader = Literal["controller", "hq", "runner", "run"]
READERS: tuple[str, ...] = get_args(Reader)


@dataclass(frozen=True, slots=True)
class ObservationSpec[R: ObservationRecord = Any]:
    kind: str
    # The connection provider whose credential reads it, or None where no one
    # connection does: a controller's report gathered through several.
    provider: str | None
    label: str
    record: type[R]
    _: KW_ONLY
    # The permissions the read needs, from its provider's table
    # (``permissions``), or that its provider asks for none. Declared as
    # what it needs whatever its parts do, and read as that and theirs.
    requires: tuple[Permission, ...] = ()
    asks_no_scope: bool = False
    # What it is read with where its provider has no ``ConnectionKind`` to say
    # it: "none" for a source that takes no key. A reading whose provider has
    # neither is refused as HQ loads.
    credential: Literal["coarse", "none"] | None = None
    # The connection provider that says the install has what it reads, where
    # it takes no key: the reading alone, empty, cannot (``page_reads``).
    tool: str | None = None
    # The parts it is read in, each with the permissions it needs,
    # where one part can be refused while the others read.
    parts: tuple[ReadingPart, ...] = ()
    # The record's name as a person would say it, and what it is in a few
    # words beside that name ("bridge · 172.21.0.0/16").
    title: Callable[[R], str] = lambda _record: ""
    describe: Callable[[R], str] = _blank
    # What a record a check stated comes to, as the check's result says it:
    # that its machine is well, or what is wrong there. None for a reading that judges nothing.
    verdict: Callable[[R], Phrase] | None = None
    # Whether that title is a sentence counting something about a name ("220
    # lookups in 1 day") rather than a name: it is led by the name it counts
    # where it is read beside others, and several stand one to a line.
    counts: bool = False
    # What a record is to the subject it joins, as a short present-tense
    # phrase shown beside its title: "Runs on Worker". A phrase of its own for
    # a join through one kind of key, where the subject stands differently to
    # it: an address runs a tunnel's connector, a container is on a network.
    relation: str = ""
    relations: Mapping[JoinKey, str] = frozendict()
    # Whether the containers a record names reach each other through it, as a
    # network's do: the topology then draws "talks to" between each pair it
    # names that are declared.
    connects: bool = False
    # What a joined record supplies, or blank. A service shows a record under
    # the facet it supplies; "runtime" and "network" name what serves an origin.
    facet: ReadingFacet | Literal[""] = ""
    # The label under a column that already names the facet: "Edge" under
    # Certificate. Blank falls back to ``label``.
    short_label: str = ""
    # When the record stops being valid, as ISO 8601, and who vouches for it.
    expires: Callable[[R], datetime | None] = _never
    # When what a record tells of happened (an upload, a run's end), as ISO
    # 8601: the newest of a reading's records is the latest by it.
    at: Callable[[R], datetime | None] = _never
    issuer: Callable[[R], str] = _blank
    read_by: Reader = "controller"
    # How often HQ reads it itself, or runs the playbooks that state it; for a controller's, a clock of its own,
    # slower than the sweep's, for a reading whose provider rations calls: read
    # when it is this old or somebody asks, and carried by every sweep between.
    # None for a controller's reads on every sweep.
    every: timedelta | None = None
    # What asks for it, as its row says it after "read" ("when an address is
    # looked up"): read then, when it is older than ``every``, never on a
    # sweep or a clock. Blank for a reading taken on one.
    on_open: str = ""
    # The provider console page for a record, built only from ids the record
    # stores (an account id, a name). Blank when the record lacks them.
    console: Callable[[R], str] = _blank
    # A resource kind whose record must front a hostname for this reading to
    # apply to it by name: an edge certificate serves a name only through a
    # proxied Cloudflare record. A zone subject is not narrowed. Blank: the
    # hostname key alone joins.
    fronted_by: str = ""
    # A resource kind whose proxied record each of a record's hostnames is
    # served as: its provider keeps the name's DNS and certificate and answers
    # it at its edge, so the name is a route that ends there, fronted as that
    # kind's record fronts. A Worker's custom domains and workers.dev address.
    fronted_as: str = ""
    # Whether a record's hostnames are names something answers at, so each
    # is a service even where nothing declares it.
    names_services: bool = False
    # The paths a record covers of a hostname it names, where it can cover
    # some and leave the rest: () for all of it, None where it does not say.
    paths_on: Callable[[R, str], tuple[str, ...] | None] | None = None
    # The hostname a record sends its names to, or "": a redirect.
    redirects_to: Callable[[R], str] = _blank
    # The status a redirect answers with; None where the record states none.
    redirect_status: Callable[[R], int | None] = _unstated
    # Where a record hands one of its hostnames on, as "host:port" or a URL,
    # or "": a tunnel's ingress service.
    upstream: Callable[[R, str], str] = _nowhere
    # A header a request carries once it has passed through what a record
    # describes: an Access application's signed assertion.
    request_header: str = ""
    # What a record tells about the connection that read it, as ``(key, value)``
    # facts the findings read off that connection's node.
    facts: Callable[[R], tuple[tuple[str, str], ...]] = lambda _record: ()
    # Whether its records are what people sent (names, addresses, messages),
    # kept for the one page whose capability covers them. The readings any
    # reader may open count them and never list them.
    withheld: bool = False
    # What HQ takes as it stores a reading, from the records it last stored
    # of the kind and the new ones: a rate across two sweeps. It returns the
    # new records with its fields set.
    from_last: Callable[[Iterable[Mapping[str, Any]], list[dict[str, Any]]], list[dict[str, Any]]] | None = None
    # The kind whose read takes this one in the same pass, its records carried
    # when that kind's are: a sweep asks for and carries both or neither
    # (``read_together``). Blank for a kind read on its own.
    read_with: str = ""

    def __post_init__(self) -> None:
        if self.every is None and self.read_by in ("hq", "runner", "run"):
            raise ValueError(
                f"{self.kind!r}: a reading HQ asks for on its own clock, or a run states, declares how often."
            )
        if self.on_open and self.every is None:
            raise ValueError(f"{self.kind!r}: a reading taken when a page opens declares how old it may get.")
        names = [part.name for part in self.parts]
        if any(not name.strip() for name in names) or len(names) != len(set(names)):
            raise ValueError(f"{self.kind!r}: parts have unique, non-blank names.")
        for part in self.parts:
            if part.provider and part.provider != self.provider:
                raise ValueError(f"{self.kind!r}: part {part.name!r} is read by the reading's provider.")
        needed = (*self.requires, *(name for part in self.parts for name in part.requires))
        object.__setattr__(self, "requires", tuple(dict.fromkeys(needed)))

    @property
    def redirects(self) -> bool:
        return self.redirects_to is not _blank

    @property
    def short(self) -> str:
        return self.short_label or self.label

    @property
    def joins_by(self) -> frozenset[JoinKey]:
        """What its records can name. One whose records name nothing is shown
        only on the connection that read it."""

        return joins_by(self.record)

    @property
    def is_container(self) -> bool:
        """Whether a record is the container it names."""

        return is_container(self.record)

    def relation_to(self, key: JoinKey) -> str:
        """The phrase for a record joined through ``key``."""

        return self.relations.get(key) or self.relation or self.label


def schema_nodes(node: Any) -> Iterator[dict[str, Any]]:
    """Every object in a JSON document, at any depth, outermost first."""

    if isinstance(node, dict):
        yield node
        for child in node.values():
            yield from schema_nodes(child)
    elif isinstance(node, list):
        for child in node:
            yield from schema_nodes(child)


def member_names(node: Any) -> Iterator[str]:
    """Every member name a JSON schema gives, at any depth: the names the
    bridge's door takes as the contract's own."""

    for found in schema_nodes(node):
        members = found.get("properties")
        if isinstance(members, dict):
            yield from members


def registry(specs: tuple[ObservationSpec, ...]) -> Mapping[str, ObservationSpec]:
    found: dict[str, ObservationSpec] = {}
    for spec in specs:
        if found.setdefault(spec.kind, spec) is not spec:
            raise ValueError(f"Duplicate observation kind {spec.kind!r}.")
    for spec in found.values():
        root = found.get(spec.read_with) if spec.read_with else spec
        if root is None or root.read_with or root.provider != spec.provider:
            raise ValueError(f"{spec.kind!r} is read with a kind of its provider that is read on its own.")
    return frozendict(found)
