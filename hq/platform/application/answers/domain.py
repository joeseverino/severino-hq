"""The shapes the domains resource answers in: each domain's row and record."""

from typing import Annotated, TypedDict

from ..answer_fields import ObservedAt, PageUrl
from ..describe import Describe, listed
from ..tone import Tone
from ..ui import ended
from .managed import HealthPart
from .parts import OptionalTone, WrittenLink


class ZoneMemberPart(TypedDict):
    hostname: Annotated[str, Describe("The hostname of a service under the domain.")]
    status: Annotated[str, Describe(ended(f"How that service stands: {listed(Tone)}"))]


class Registration(TypedDict):
    """The domain's registration as last read: when it runs out and whether it renews."""

    expires: Annotated[str, Describe("When the registration runs out, an ISO 8601 date-time.")]
    source: Annotated[str, Describe("Where the date was read from: the registrar by name, or `the public registry`.")]
    auto_renew: Annotated[
        bool | None, Describe("Whether the registrar renews it on its own; null when the registrar was not read.")
    ]


class DomainRow(TypedDict):
    name: Annotated[str, Describe("The domain's name, the key to read one by.")]
    node: Annotated[str, Describe("The domain's id on the map: `zone:` and its name.")]
    url: PageUrl
    declaration: Annotated[str, Describe("The key of HQ's record of the domain's DNS zone; empty when HQ keeps none.")]
    services: Annotated[list[ZoneMemberPart], Describe("The services under the domain, HQ's own among them.")]
    registration: Registration | None


class DnsRecordPart(TypedDict):
    name: Annotated[str, Describe("The name in the zone the record is for.")]
    record_type: Annotated[str, Describe("The record's type, such as `A`, `CNAME` or `TXT`.")]
    value: Annotated[str, Describe("The record's value, as the zone lists it.")]
    proxied: Annotated[bool, Describe("Whether the DNS service proxies traffic for it.")]
    ttl: Annotated[int, Describe("How long a resolver may keep it, in seconds; 1 leaves it to the DNS service.")]
    declaration: Annotated[str, Describe("The key of HQ's record of it; empty for none.")]
    observed_only: Annotated[bool, Describe("True when only the live zone holds it, with no HQ record.")]
    manageable: Annotated[bool, Describe("Whether HQ can declare a record of its type; false for one HQ only lists.")]
    secondary: Annotated[
        bool, Describe("Whether it states policy or proves ownership, such as a TXT or CAA record, over routing.")
    ]
    service: Annotated[str, Describe("The hostname of the service it declares; empty for a type that declares none.")]
    health: Annotated[HealthPart | None, Describe("The health of HQ's record. Null when HQ has none.")]
    edits: Annotated[bool, Describe("Whether HQ's record of it offers an edit.")]
    removes: Annotated[
        str,
        Describe(
            "How HQ's record of it is removed: `delete` at its provider, or `forget` HQ's record of it. "
            "Empty when no removal is offered."
        ),
    ]
    summary: Annotated[
        str,
        Describe(
            "A short value that tells it apart from records of the same name and type. Empty when none share them."
        ),
    ]


class InsightRowPart(TypedDict):
    title: Annotated[str, Describe("What the row names.")]
    detail: Annotated[str, Describe("The one fact that sets it apart; empty for none.")]
    url: Annotated[str, Describe("Its page; empty for none.")]
    status: OptionalTone
    badge: Annotated[str, Describe("That state in words; empty for none.")]


class LinkGroupPart(TypedDict):
    label: Annotated[str, Describe("What the things it names are to the domain, such as `Served by`.")]
    links: Annotated[list[WrittenLink], Describe("The things it names.")]


class InsightPart(TypedDict):
    label: Annotated[str, Describe("What the insight is about, in a few words.")]
    value: Annotated[str | list[str], Describe("What HQ found, in a few words, or the parts of a line of them.")]
    detail: Annotated[str, Describe("More on it, in a sentence; empty for none.")]
    url: Annotated[str, Describe("Where to look into it; empty for none.")]
    rows: Annotated[list[InsightRowPart], Describe("The whole list a counted `value` stands for; empty for none.")]
    links: Annotated[list[LinkGroupPart], Describe("What it names, each group under what it is to the domain.")]
    note: Annotated[str, Describe("A reason kept beside it, in a line; empty for none.")]
    note_title: Annotated[str, Describe("The note's full reason, where `note` says it in fewer words; empty for none.")]
    card: Annotated[str, Describe("The card a finding about the domain names, whose problems lead it; empty for none.")]


class DomainRecord(DomainRow):
    """One domain with its records, its connection and what HQ makes of it."""

    connection_ref: Annotated[str, Describe("The connection that reads the domain's DNS records; empty for none.")]
    observed_only: Annotated[
        bool, Describe("Whether HQ keeps no record of it and reads it through a connection that cannot change it.")
    ]
    adoption: Annotated[
        str,
        Describe(
            "The handle `infrastructure.zone.adopt` takes to manage the domain as read. Empty when HQ already "
            "manages it or cannot."
        ),
    ]
    reachable: Annotated[bool, Describe("Whether that connection answered its last read.")]
    observed_at: ObservedAt | None
    records: Annotated[list[DnsRecordPart], Describe("The domain's DNS records as last read.")]
    insights: Annotated[list[InsightPart], Describe("What HQ makes of the domain.")]
