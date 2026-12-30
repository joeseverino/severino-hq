"""What the public internet says about a name or an address.

Two questions HQ cannot answer from the inside: what the world resolves any
name to, since a resolver here follows the internal rewrites
(``application.zones.public_answers_for`` covers the names HQ publishes), and
who a public address belongs to, which only the registries know. The handlers
are ``read`` capabilities, so every interface reaches this one implementation.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from django.utils.timezone import now
from pydantic import Field, IPvAnyAddress, StringConstraints

from hq.domains.control_plane.dns_lookup import LookupUnavailable, registry, resolve
from hq.domains.control_plane.names import HOSTNAME_LENGTH, HOSTNAME_PATTERN, normalized_hostname
from hq.platform.core import outbound_allowed
lazy from hq.domains.control_plane.observations import stored_record
lazy from hq.domains.control_plane.observations.public_registry import (
    ADDRESS_KIND,
    REVERSE_DNS_KIND,
    AddressHolderRecord,
    ReverseDnsRecord,
)

from . import tables
from .answer_fields import ObservedAt
from .command_fields import Checked, Describe
from .contracts import Effect
from .display_words import Code
from .integration_specs import CapabilitySpec, command_adapter
from .labels import Listed
from .projection import iso
from .quoted import Quoted
from .reach import is_documentation, is_public, network_of
from .reasons import Reason
from .security import Capability, Principal
from .tables import Cell, DataTable, Fact, codes
lazy from .action_links import Press
lazy from .facts import kept_by
lazy from .inventory import keep
lazy from .moments import moment
lazy from .pages import PageAction
lazy from .public_registry import read_address

# The types HQ asks for, in the order a person reads them. The resolver matches
# these case-sensitively and answers an unknown one with an empty list rather
# than an error, so an unrecognized type would be indistinguishable from a name
# with no records. Fixing the set here means that cannot happen.
RECORD_TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "NS", "SOA", "CAA")

LOOK_UP_NAME = "lookup.name.read"
LOOK_UP_ADDRESS = "lookup.address.read"
# Its modes where an address is shown: looked up for the first time, and
# read again beside what HQ holds of it.
FIRST = "first"
AGAIN = "again"


def _stripped(value: object) -> str:
    # Text alone: Pydantic's address type reads a number, or false, as an
    # address of its own.
    if not isinstance(value, str):
        raise ValueError
    return value.strip()


@dataclass(frozen=True, slots=True)
class NameCommand:
    """A name to ask a public resolver about, refused here unless it is one,
    so the provider never sees whatever else was typed."""

    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=HOSTNAME_LENGTH, pattern=HOSTNAME_PATTERN),
        Field(title="Hostname"),
        Describe(api="The hostname to resolve.", examples=("example.com",)),
    ]


@dataclass(frozen=True, slots=True)
class AddressCommand:
    """An address to ask the public registries about.

    ``refresh`` asks again rather than reading the stored answer. The default
    is the stored one: an allocation moves between organizations rarely and a
    PTR record changes when somebody reconfigures a network, so re-asking per
    page load spends a stranger's rate limit to hear the same thing, and
    discloses, every time, which addresses HQ is interested in.
    """

    address: Annotated[
        IPvAnyAddress,
        Checked(_stripped, Reason("ip_address", "must be an IP address"), mode="before"),
        Field(title="IP address"),
        Describe(api="The IP address to look up.", examples=("1.1.1.1",)),
    ]
    refresh: Annotated[bool, Describe(api="Ask again rather than reading the stored answer.")] = False


def _flatten(data: Any) -> str:
    """One record's value as a line of text.

    The resolver types `data` differently per record type: a string for A and
    TXT, an object for MX, CAA and SOA. Flattened once here so no surface
    downstream branches on record type to render a row, and so a type added
    later degrades to readable JSON rather than an exception.
    """

    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        if {"priority", "exchange"} <= data.keys():
            return f"{data['priority']} {data['exchange']}".strip()
        # CAA carries one tag per record and the tag name is the key, so the
        # property is which tag is present rather than a fixed field. Every
        # tag is matched, so `issuewild` renders as readably as `issue`.
        for tag in ("issue", "issuewild", "iodef", "contactemail"):
            if tag in data:
                return f'{data.get("critical", 0)} {tag} "{data[tag]}"'
        if "nsname" in data:
            return f"{data.get('nsname', '')} {data.get('hostmaster', '')}".strip()
        return json.dumps(data, sort_keys=True)
    return str(data)


def entity_name(payload: dict, role: str) -> str:
    """The name an RDAP entity list gives the entity holding ``role``.

    RDAP carries contacts as jCard, which is an array-of-arrays with the useful
    string three levels down. Read defensively rather than indexed: registries
    differ in how much they publish, and a missing contact is normal.
    """

    for entity in payload.get("entities") or ():
        if not isinstance(entity, dict):
            continue
        if role not in (entity.get("roles") or ()):
            continue
        card = entity.get("vcardArray")
        rows = card[1] if isinstance(card, list) and len(card) > 1 else ()
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, list) and len(row) > 3 and row[0] == "fn":
                return str(row[3])
    return ""


def _registrant(payload: dict) -> str:
    """The organization an RDAP entity list names as holding the allocation."""

    return entity_name(payload, "registrant")


class Allocation(TypedDict, total=False):
    """Who an address was allocated to, as the registry that allocated it says; empty when it could not be read."""

    organization: Annotated[str, Describe("The organization it was allocated to.")]
    name: Annotated[str, Describe("The registry's name for the allocation.")]
    handle: Annotated[str, Describe("The registry's handle for the allocation.")]
    country: Annotated[str, Describe("The country the registry files it under, as a two-letter code.")]
    type: Annotated[str, Describe("The type of allocation, as the registry says it.")]
    range: Annotated[str, Describe("The first and last address of the allocation.")]
    prefixes: Annotated[list[str], Describe("The allocation as CIDR prefixes.")]


def allocation_of(held: dict) -> Allocation:
    """An RDAP address answer as the fields HQ keeps."""

    prefixes = [
        f"{item.get('v4prefix') or item.get('v6prefix')}/{item.get('length')}"
        for item in (held.get("cidr0_cidrs") or ())
        if isinstance(item, dict)
    ]
    return {
        "organization": _registrant(held),
        "name": str(held.get("name") or ""),
        "handle": str(held.get("handle") or ""),
        "country": str(held.get("country") or ""),
        "type": str(held.get("type") or ""),
        "range": " – ".join(
            part
            for part in (
                str(held.get("startAddress") or ""),
                str(held.get("endAddress") or ""),
            )
            if part
        ),
        "prefixes": prefixes,
    }


class NameAnswer(TypedDict):
    """One record a resolver returned for a name."""

    type: Annotated[str, Describe("The record's type, such as `A` or `MX`.")]
    name: Annotated[str, Describe("The name the record is for.")]
    value: Annotated[str, Describe("What the record holds, in one line.")]


# The public records a name answers with, each by its type, its name and what it says.
NAME_ANSWERS = (
    tables.Field("Type", kind="identifier", value=lambda answer: Cell(answer["type"], readout=True)),
    tables.Field("Name", kind="identifier", drop=1, value=lambda answer: Cell(answer["name"])),
    tables.Field("Answer", kind="identifier", value=lambda answer: Cell(answer["value"], readout=True)),
)


def answers_table(answers: list[NameAnswer]) -> DataTable:
    """The public records a lookup of a name found."""

    return DataTable.of("Public records", NAME_ANSWERS, answers, region={"empty": "No public records."})


class NameLookedUp(TypedDict):
    """What a resolver outside this network returns for a name."""

    ok: Literal[True]
    name: Annotated[str, Describe("The hostname asked about, as HQ normalized it.")]
    resolver: Annotated[str, Describe("The public resolver that answered.")]
    answers: Annotated[list[NameAnswer], Describe("Each record the resolver returned.")]
    resolves: Annotated[bool, Describe("Whether the name has any record at all.")]


def ask_name(
    command: NameCommand,
    *,
    resolver: Callable[..., dict] | None = None,
) -> NameLookedUp:
    """What a resolver outside this network returns for a name."""

    wanted = normalized_hostname(command.name)
    # The gateways are injected defaults, so no test here opens a socket.
    # Resolve at execution time so scoped replacements also cover registry calls.
    resolver = resolver or resolve
    with outbound_allowed.allowed("lookup"):
        payload = resolver("api/dns", {"domain": wanted, "types": ",".join(RECORD_TYPES)})
    records = payload.get("records")
    server = payload.get("server")
    answers: list[NameAnswer] = [
        {
            "type": str(item.get("type", "")),
            "name": str(item.get("name", "")),
            "value": _flatten(item.get("data")),
        }
        for item in (records if isinstance(records, list) else ())
        if isinstance(item, dict) and item.get("type")
    ]
    # The TTL this resolver reports is 300 on every record of every name, which
    # is not a TTL. Dropped rather than shown: a number that never varies reads
    # as measured and is not.
    return {
        "ok": True,
        "name": wanted,
        "resolver": str(server.get("name", "")) if isinstance(server, dict) else "",
        "answers": answers,
        "resolves": bool(answers),
    }


def look_up_name(command: NameCommand, *, asked: NameLookedUp) -> NameLookedUp:
    return asked


# What an address nobody on the internet can describe is, said as precisely
# as HQ's own ranges allow.
_UNROUTED = {
    "tailnet": "This is a tailnet address. Only devices on the tailnet can reach it.",
    "network": "This is a private address.",
    "loopback": "This is a loopback address. It always points to the machine using it.",
}


def _unrouted(address: str) -> str:
    if is_documentation(address):
        return "This address is reserved for documentation. Nothing on the internet uses it."
    return _UNROUTED.get(network_of(address), "This address is not on the public internet, so nothing there knows it.")


def _address_answer(command: AddressCommand) -> tuple[Any, AddressLookedUp | None]:
    """The parsed address and what HQ can say about it without asking anyone.

    The stored readings, or for a non-routable address the local answer; None
    when only the registries could say.
    """

    parsed = command.address
    if not is_public(str(parsed)):
        return parsed, {
            "ok": True,
            "address": str(parsed),
            "version": parsed.version,
            "hostnames": [],
            "note": _unrouted(str(parsed)),
        }
    named = kept_by(ReverseDnsRecord, "address").get(str(parsed))
    if named is None:
        return parsed, None
    return parsed, _answer(parsed, named, kept_by(AddressHolderRecord, "address").get(str(parsed)))


def _answer(parsed: Any, named: ReverseDnsRecord, held: AddressHolderRecord | None) -> AddressLookedUp:
    """One address's answer from its two readings: what its reverse DNS names
    it, and who the registry says holds it."""

    answer: AddressLookedUp = {
        "ok": True,
        "address": str(parsed),
        "version": parsed.version,
        "hostnames": list(named.hostnames),
        "note": named.note or named.unread,
    }
    if not named.unread:
        answer["arpa"] = named.arpa
        answer["resolver"] = named.resolver
    # Every field the registry's answer has, its default where the record left one out.
    answered = held.model_dump(mode="json") if held and not held.unread else {}
    answer["allocation"] = cast(
        Allocation, {field: answered[field] for field in Allocation.__annotations__ if answered}
    )
    read = [record.read_at for record in (named, held) if record is not None and record.read_at is not None]
    if read:
        answer["observed_at"] = iso(max(read))
    return answer


def address_facts(address: str, read: Mapping[str, Any] | None) -> tuple[Fact, ...]:
    """What HQ holds of a public address, as every page says it: its names and
    whom it was allocated to, when that was read and the press that reads it
    again; or, with nothing held, what looking it up sends and the press that does."""

    def look_up(mode: str) -> PageAction | None:
        return PageAction.of(Press(LOOK_UP_ADDRESS, sends={"address": address}, variant=mode))

    if read is None:
        sent = "Looking it up sends this address to reverse DNS and the address registry."
        return (Fact("Address", Code(address), Cell(sent, muted=True), press=look_up(FIRST)),)
    at = moment(read.get("observed_at"), naive="keep")
    held = read.get("allocation") or {}
    prefixes = map(Code, held.get("prefixes") or ())
    return (
        Fact(
            "Address",
            Listed(Code(read["address"]), Cell(f"IPv{read['version']}", muted=True), join="spaced"),
            Cell.reading(at=at, muted=True) if at else (),
            press=look_up(AGAIN) if at else None,
        ),
        Fact("Reverse DNS", codes(read.get("hostnames") or ())),
        Fact("Allocated to", Cell(Quoted(held.get("organization") or held.get("name") or ""), name=True)),
        Fact("Block", Listed(*prefixes, Cell(held.get("country") or "", muted=True), join="spaced")),
        Fact("Range", Quoted(held.get("range") or "")),
        Fact("Registry handle", Code(held.get("handle") or "")),
        Fact("Note", Cell(read.get("note") or "", muted=True)),
    )


def stored_address(address: str, *, principal: Principal) -> AddressLookedUp | None:
    """What HQ already holds about an address. Asks no one and writes nothing."""

    # The address panel's GET reads this outside the runner, so it checks here
    # what LOOK_UP_ADDRESS's spec checks for the capability, and validates the
    # address as its command does.
    principal.require(Capability.LOOK_UP_PUBLIC_RECORDS)
    return _address_answer(command_adapter(AddressCommand).validate_python({"address": address}))[1]


class AddressLookedUp(TypedDict):
    """What the public internet says about one address, or HQ where it is not public."""

    ok: Literal[True]
    address: Annotated[str, Describe("The address asked about, as HQ normalized it.")]
    version: Annotated[int, Describe("Which IP version it is, 4 or 6.")]
    hostnames: Annotated[list[str], Describe("The names its reverse DNS gives it.")]
    note: Annotated[
        str,
        Describe("What HQ or a registry says beside the answer, such as that no PTR record exists; empty for none."),
    ]
    arpa: NotRequired[Annotated[str, Describe("Its reverse DNS name; absent when that could not be read.")]]
    resolver: NotRequired[
        Annotated[str, Describe("The resolver that answered for its reverse DNS; absent when that could not be read.")]
    ]
    allocation: NotRequired[Allocation]
    observed_at: NotRequired[ObservedAt]


@dataclass(frozen=True, slots=True)
class AddressAsked:
    """What the two registries answered about one address; ``held`` is None where who holds it could not be read."""

    observed_at: datetime
    named: dict[str, Any]
    held: dict[str, Any] | None


def ask_address(
    command: AddressCommand,
    *,
    resolver: Callable[..., dict] | None = None,
    allocations: Callable[..., dict] | None = None,
) -> AddressAsked | AddressLookedUp:
    """What the public internet says about one address.

    Two registries, because they answer differently: reverse DNS is published
    by whoever holds the address, RDAP by the registry that allocated it. Both
    are reported rather than reconciled.
    """

    # A non-routable address is answered locally rather than asked about: the
    # resolver would find nothing and return a body that looks like an answer,
    # having been told an address from inside the estate to get there.
    parsed, known = _address_answer(command)
    # Resolved at execution time, as ask_name's is.
    resolver = resolver or resolve
    allocations = allocations or registry
    if known is not None and (not command.refresh or not is_public(str(parsed))):
        return known
    address = str(parsed)
    observed_at = now()
    # Each registry is asked independently and neither is allowed to take the
    # other down with it. One answering is a better panel than none, and which
    # one failed is visible in what is missing.
    named: dict[str, Any] = {"address": address}
    try:
        with outbound_allowed.allowed("lookup"):
            answer = resolver("api/reverse-dns", {"ip": address})
    except LookupUnavailable:
        named["unread"] = "Reverse DNS could not be read."
    else:
        hostnames = answer.get("hostnames")
        found = [str(item) for item in (hostnames if isinstance(hostnames, list) else ()) if item]
        server = answer.get("server")
        named["hostnames"] = found
        named["arpa"] = str(answer.get("arpaName") or "")
        named["resolver"] = str(server.get("name", "")) if isinstance(server, dict) else ""
        # A 200 carrying an `error` key is this resolver reporting "resolved
        # fine, found nothing". Carried as a note rather than raised: no PTR
        # record is a fact about the address, not a failed lookup.
        if not found:
            named["note"] = str(answer.get("error") or "No PTR record exists.")
    try:
        with outbound_allowed.allowed("lookup"):
            held = read_address(address, allocations)
    except LookupUnavailable:
        held = None
    return AddressAsked(observed_at, named, held)


def look_up_address(command: AddressCommand, *, asked: AddressAsked | AddressLookedUp) -> AddressLookedUp:
    """Keep what the registries answered, and answer with it."""

    if not isinstance(asked, AddressAsked):
        return asked
    at, named = asked.observed_at, asked.named
    # Written even when a registry failed. A partial answer is still worth not
    # asking for again a second later, and `refresh` is how an operator says
    # the stored one is not good enough.
    keep(REVERSE_DNS_KIND, "address", named, read_at=at, failed=str(named.get("unread", "")))
    if asked.held is None:
        # A failed read never replaces who the registry said holds it.
        held = kept_by(AddressHolderRecord, "address").get(named["address"])
    else:
        keep(ADDRESS_KIND, "address", asked.held, read_at=at)
        held = stored_record(ADDRESS_KIND, {**asked.held, "read_at": iso(at)}, AddressHolderRecord)
    named_read = stored_record(REVERSE_DNS_KIND, {**named, "read_at": iso(at)}, ReverseDnsRecord)
    return _answer(command.address, named_read, held)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        # Capabilities that read something HQ does not hold. Both are `read`, so
        # neither takes an idempotency key and neither writes: asking a
        # registry the same question twice is the same question twice.
        CapabilitySpec(
            LOOK_UP_NAME,
            "Look up a hostname in public DNS.",
            Effect.READ,
            Capability.LOOK_UP_PUBLIC_RECORDS,
            NameCommand,
            look_up_name,
            asks=ask_name,
            execution_notes=(
                "Validate the hostname before anything leaves this machine.",
                (
                    "Ask one resolver outside this network, so internal rewrites cannot "
                    "answer a question about the public internet."
                ),
                "Return the records as the resolver gave them, without the TTL, which this resolver fixes.",
            ),
            label="Look up a name",
        ),
        CapabilitySpec(
            LOOK_UP_ADDRESS,
            "Ask what name and which allocation a public address belongs to.",
            Effect.READ,
            Capability.LOOK_UP_PUBLIC_RECORDS,
            AddressCommand,
            look_up_address,
            asks=ask_address,
            execution_notes=(
                (
                    "Refuse a private address locally; nothing outside can describe it, "
                    "and asking would disclose it for no answer."
                ),
                "Read reverse DNS, which the address holder publishes and which usually carries a brand name.",
                (
                    "Read the RDAP allocation, which the registry publishes and which "
                    "carries the company. Either registry may fail without the other."
                ),
            ),
            label="Look up an address",
            variants=((FIRST, "Look up"), (AGAIN, "Look up again")),
        ),
    )
