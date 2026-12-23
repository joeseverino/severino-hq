"""The DNS record types HQ writes and reads, and what each one means."""

from dataclasses import KW_ONLY, dataclass
from typing import Literal, get_args


@dataclass(frozen=True, slots=True)
class DNSRecordType:
    """One record type, and everything the rest of HQ needs to know about it.

    Record types differ in ways that reach every layer: whether the name is
    expected to answer, whether Cloudflare will proxy it, what the value even
    means, and what stops working when it is removed. Stated once here, those
    differences are read by the service view, the form, the reconciler and the
    removal page.
    """

    id: str
    label: str
    _: KW_ONLY
    # Whether a record of this type brings a service into existence. An address
    # record answers "where does this name point"; every other type states a
    # fact *about* a name without promising that anything serves it. Listing a
    # DMARC policy as a service would put a hostname on the board that nothing
    # is expected to answer, and then report it as unserved forever.
    declares_service: bool
    # What the value is called, and what a correct one looks like. The form is
    # generated from the model, so a type-specific prompt has to come from here
    # rather than from a single field description that is wrong for five types.
    value_label: str
    value_help: str
    # Cloudflare only proxies address records. Offering the toggle elsewhere
    # invites a change the API rejects a minute later, in a job result.
    proxyable: bool = False
    # What breaks if this record goes away. Public DNS is destructive in a way
    # an internal rewrite is not: an internal rewrite that disappears makes one
    # name stop resolving on the LAN, and a missing MX silently bounces mail.
    removal_impact: str = ""
    # Whether this type states policy or proves ownership rather than sending
    # anything anywhere. A zone's day-to-day question is where traffic goes, and
    # a domain apex answers it under four CAA records and three verification
    # strings, so these are listed apart, folded away, rather than first.
    secondary: bool = False
    # Whether a record of this type is tried in an order, by a priority it must carry.
    takes_priority: bool = False
    # What its value must look like, where Cloudflare holds it to a form.
    value_pattern: str = ""


# One expression, used both to validate a CAA value and to take it apart, so a
# value the form accepts is one the canonicalizer can parse.
CAA_VALUE_PARTS = r'^\s*([0-9]{1,3})\s+(issue|issuewild|iodef)\s+"([^"]*)"\s*$'


DNS_RECORD_TYPES: tuple[DNSRecordType, ...] = (
    DNSRecordType(
        "A",
        "A: IPv4 address",
        declares_service=True,
        value_label="IPv4 address",
        value_help="For example 203.0.113.10.",
        proxyable=True,
        removal_impact="This name stops resolving. Anything served at it goes offline.",
    ),
    DNSRecordType(
        "AAAA",
        "AAAA: IPv6 address",
        declares_service=True,
        value_label="IPv6 address",
        value_help="For example 2001:db8::10.",
        proxyable=True,
        removal_impact="This name stops resolving over IPv6.",
    ),
    DNSRecordType(
        "CNAME",
        "CNAME: alias to another name",
        declares_service=True,
        value_label="Target hostname",
        value_help="The name this one is an alias for.",
        proxyable=True,
        removal_impact="This name stops resolving. Anything served at it goes offline.",
    ),
    DNSRecordType(
        "TXT",
        "TXT: text record",
        declares_service=False,
        value_label="Text value",
        value_help="Quoted text, such as SPF policy or a verification challenge.",
        removal_impact=(
            "If this is SPF, DMARC or a domain verification, mail "
            "authentication weakens or the domain loses verification."
        ),
        secondary=True,
    ),
    DNSRecordType(
        "MX",
        "MX: mail exchanger",
        declares_service=False,
        value_label="Mail server hostname",
        value_help="The host that accepts mail for this domain.",
        removal_impact="Mail for this domain stops being delivered.",
        takes_priority=True,
    ),
    DNSRecordType(
        "CAA",
        "CAA: permitted certificate authority",
        declares_service=False,
        value_label="CAA value",
        value_help='Flags, tag and value, e.g. 0 issue "letsencrypt.org".',
        removal_impact=("If this is the last CAA record, any certificate authority can issue for this domain."),
        secondary=True,
        value_pattern=CAA_VALUE_PARTS,
    ),
)


DNS_RECORD_TYPES_BY_ID = {record_type.id: record_type for record_type in DNS_RECORD_TYPES}


# Declared statically so the annotation is a real type, and checked against the
# registry below so the two cannot drift.
DNSRecordTypeId = Literal["A", "AAAA", "CNAME", "TXT", "MX", "CAA"]

if set(DNS_RECORD_TYPES_BY_ID) != set(get_args(DNSRecordTypeId)):
    raise ValueError("DNS record type registry and its annotation disagree; a type was added to one and not the other.")
