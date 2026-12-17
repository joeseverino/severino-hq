"""Public DNS: the record-type registry, Cloudflare records and the zones they live in."""

import re
from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass
from typing import Annotated, Any, Literal, get_args, override

from django.utils.text import get_text_list
from pydantic import Field, GetJsonSchemaHandler, model_validator
from pydantic_core import CoreSchema

from hq.platform.application.command_fields import Choices, Reason, RequiredText, checked
from hq.platform.application.describe import Describe
from hq.platform.application.routes import reverse
from hq.platform.application.tone import Phrase, Tone, TonedChoices

from ..connection_shapes import API_TOKEN, ConnectionRef
from ..consoles import cloudflare_dashboard
from ..credential_spec import Extender, Granted, Minter, listed
from ..inbound_spec import InboundSpec, SignatureScheme
from ..names import LEADS_TO, normalized_hostname
from ..observations import cloudflare as readings
from ..observations.contract import ReadingPart
from ..permissions import Cloudflare, Permission
from ..provider_spec import (
    ConnectionKind,
    NameContext,
    Observes,
    ProviderModel,
    ProviderSpec,
    ReadoutRow,
    SharedValue,
    applies,
    locked,
    named_page,
)

DNS_RECORD_KIND = "cloudflare.dns_record"
ZONE_KIND = "cloudflare.zone"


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
_CAA_VALUE_PARTS = r'^\s*(\d{1,3})\s+(issue|issuewild|iodef)\s+"([^"]*)"\s*$'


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
        value_pattern=_CAA_VALUE_PARTS,
    ),
)


DNS_RECORD_TYPES_BY_ID = {record_type.id: record_type for record_type in DNS_RECORD_TYPES}


# Declared statically so the annotation is a real type, and checked against the
# registry below so the two cannot drift.
DNSRecordTypeId = Literal["A", "AAAA", "CNAME", "TXT", "MX", "CAA"]

if set(DNS_RECORD_TYPES_BY_ID) != set(get_args(DNSRecordTypeId)):
    raise ValueError("DNS record type registry and its annotation disagree; a type was added to one and not the other.")


class CloudflareDNSRecordSpec(ProviderModel):
    """One DNS record in a Cloudflare zone, as HQ keeps it."""

    zone: RequiredText = Field(
        max_length=253,
        title="Zone",
        description="The record's domain, e.g. example.com.",
    )
    name: RequiredText = Field(
        max_length=253,
        title="Hostname",
        description="The full name, e.g. app.example.com.",
    )
    record_type: Annotated[DNSRecordTypeId, Describe(api="The record's DNS type.")] = Field(title="Record type")
    content: RequiredText = Field(
        max_length=2048,
        title="Value",
        description=(
            "An IP address for A and AAAA, a hostname for CNAME and MX, quoted text for TXT. "
            'For CAA, a value such as 0 issue "letsencrypt.org".'
        ),
    )
    priority: int | None = Field(
        default=None,
        ge=0,
        le=65535,
        title="Priority",
        description="MX only. Lower numbers are tried first.",
    )
    proxied: bool = Field(
        default=False,
        title="Proxy through Cloudflare",
        description=(
            "A, AAAA and CNAME only. On: traffic goes through Cloudflare, which hides your address "
            "and adds caching, WAF and its certificate. Off: visitors reach "
            "your address directly."
        ),
    )
    ttl: int = Field(
        default=1,
        ge=1,
        le=86400,
        title="TTL",
        description="Seconds resolvers may cache this. 1 is automatic.",
    )

    @model_validator(mode="after")
    @checked
    def type_shape(self) -> CloudflareDNSRecordSpec:
        """Reject at the form what Cloudflare would reject a minute later.

        Every rule here is one the API enforces anyway. Enforcing them at the
        edge turns a failed job into a red field next to the answer that caused
        it, which is the difference between a correction and an investigation.
        Each is read from its record type, which ``_by_type`` says in the schema.
        """

        record_type = DNS_RECORD_TYPES_BY_ID[self.record_type]
        if self.priority is not None and not record_type.takes_priority:
            raise _PRIORITY_UNUSED.refused()
        if record_type.takes_priority and self.priority is None:
            raise _NEEDS_PRIORITY[record_type.id].refused()
        if self.proxied and not record_type.proxyable:
            raise _NOT_PROXIED[record_type.id].refused()
        if self.proxied and self.ttl != 1:
            # Cloudflare drives the TTL of a proxied record itself and returns 1
            # for it regardless of what was sent. Storing anything else would
            # make every reconciliation report drift against a value the
            # provider will never agree to.
            raise _PROXIED_TTL.refused()
        if record_type.value_pattern and not re.match(record_type.value_pattern, self.content):
            raise _VALUE_FORM[record_type.id].refused()
        return self

    @classmethod
    @override
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        declared: dict[str, Any] = handler(schema)
        handler.resolve_ref_schema(declared)["anyOf"] = [_by_type(record_type) for record_type in DNS_RECORD_TYPES]
        return declared


_PRIORITIZED = tuple(record_type.id for record_type in DNS_RECORD_TYPES if record_type.takes_priority)
_PRIORITY_UNUSED = Reason(
    "dns_priority_unused", f"sets a priority, which only {get_text_list(list(_PRIORITIZED), 'and')} records take"
)
_NEEDS_PRIORITY = {
    kind: Reason(f"dns_{kind.lower()}_priority", f"is a record of type {kind}, which needs a priority")
    for kind in _PRIORITIZED
}
_NOT_PROXIED = {
    record_type.id: Reason(
        f"dns_{record_type.id.lower()}_proxied", f"proxies a record of type {record_type.id}, which Cloudflare cannot"
    )
    for record_type in DNS_RECORD_TYPES
    if not record_type.proxyable
}
_PROXIED_TTL = Reason("dns_proxied_ttl", "proxies a record, whose TTL stays automatic (1)")
_VALUE_FORM = {
    record_type.id: Reason(
        f"dns_{record_type.id.lower()}_value",
        f"has a {record_type.id} value not in its form: {record_type.value_help.removesuffix('.')}",
    )
    for record_type in DNS_RECORD_TYPES
    if record_type.value_pattern
}


def _by_type(record_type: DNSRecordType) -> dict[str, Any]:
    """What ``type_shape`` holds a record of ``record_type`` to, as a schema
    branch beside the spec's fields: whether it carries a priority, whether it
    may be proxied (and then leaves TTL automatic), and its value's form."""

    proxied: dict[str, Any] = {"properties": {"proxied": {"const": False}}}
    branch: dict[str, Any] = {
        "properties": {
            "record_type": {"const": record_type.id},
            "priority": {"not": {"type": "null"}} if record_type.takes_priority else {"type": "null"},
        },
        "required": ["record_type", "priority"] if record_type.takes_priority else ["record_type"],
        "anyOf": [proxied, {"properties": {"ttl": {"const": 1}}}] if record_type.proxyable else [proxied],
    }
    if record_type.value_pattern:
        branch["properties"]["content"] = {"pattern": record_type.value_pattern}
    return branch


# Cloudflare's SSL/TLS encryption modes, weakest first, as its zone setting
# ``ssl`` takes them (Zone Settings, Edit zone setting).
SSLMode = Literal["off", "flexible", "full", "strict"]
# The lowest TLS version a zone accepts, as its setting ``min_tls_version`` takes it, lowest first.
TLSVersion = Literal["1.0", "1.1", "1.2", "1.3"]


class CloudflareZoneSpec(ProviderModel):
    """A domain HQ is responsible for.

    The credential sees every zone on the account, and a parked domain looks
    like a live one to a token, so declaring a zone is how an operator makes it
    HQ's business. The connection that serves it is the one its read came
    through, kept in its status. Its TLS settings are a declaration of their
    own (`cloudflare.zone_tls`), so declaring a domain changes nothing at
    Cloudflare.
    """

    zone: RequiredText = Field(
        max_length=253,
        title="Domain",
        description="The domain itself, e.g. example.com.",
    )


def _dns_record_answers(spec: dict[str, Any]) -> tuple[str, ...]:
    """Only the record types that name an address.

    A CNAME resolves to another name, and who can reach *that* is that name's
    statement to make rather than this one's.
    """

    if str(spec.get("record_type", "")) not in ("A", "AAAA"):
        return ()
    content = str(spec.get("content", "")).strip()
    return (content,) if content else ()


def _dns_record_hostnames(spec: dict[str, Any]) -> tuple[str, ...]:
    # A TXT record carries policy (an SPF entry, a validation challenge) not
    # a service. Naming one would put a hostname on the board that nothing is
    # expected to serve, and then permanently report it as unserved. The same is
    # true of MX and CAA, which is why the answer comes from the record-type
    # registry rather than from a list of exceptions maintained here.
    record_type = DNS_RECORD_TYPES_BY_ID.get(spec["record_type"])
    if record_type is None or not record_type.declares_service:
        return ()
    return (spec["name"],)


def _dns_record_origin(spec: dict[str, Any]) -> str:
    """Where a record sends the name, when the record itself is the answer.

    An internal name is routed by a proxy, so the proxy declares the origin. A
    public name pointed straight at something (a CNAME to a Pages site, an A
    record to a host) is routed by the record.

    Only address types answer. A TXT or CAA record routes nothing.
    """

    record_type = DNS_RECORD_TYPES_BY_ID.get(str(spec.get("record_type", "")).upper())
    if record_type is None or not record_type.declares_service:
        return ""
    return str(spec.get("content", "")).strip()


def _dns_record_value(spec: dict[str, Any]) -> str:
    """The record as one line, the way a zone file would state it."""

    parts = [str(spec.get("record_type", "")).strip()]
    if spec.get("priority") is not None:
        parts.append(str(spec["priority"]))
    parts.append(str(spec.get("content", "")).strip())
    return " ".join(part for part in parts if part)


def _dns_record_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    # Both sides through the same formatter, so desired and read-back values
    # compare equal.
    observed = _dns_record_value(status) if status.get("content") else ""
    rows = [ReadoutRow("Record", _dns_record_value(spec), observed, ("record_type", "priority", "content"))]
    if spec.get("proxied"):
        # Worth its own row: a proxied record resolves to Cloudflare rather than
        # to the address authored here, so an operator comparing this page
        # against `dig` sees two different answers and needs to know why.
        rows.append(ReadoutRow("Proxied", "Through Cloudflare", "", ("proxied",)))
    return tuple(rows)


def _dns_record_from_record(record: dict[str, Any]) -> dict[str, Any]:
    """A Cloudflare record, as the spec that would reproduce it exactly.

    Adoption is only safe if the declaration starts out equal to the world, so
    every field the reconciler sends is captured here, including the ones an
    operator would never think to set. ``priority`` is read back only for MX
    because Cloudflare reports 0 for types that do not have one, and storing
    that would fail the spec's own validation on the next edit.
    """

    spec = {
        "zone": record.get("zone", ""),
        "name": record.get("name", ""),
        "record_type": record.get("record_type", ""),
        "content": record.get("content", ""),
        "proxied": bool(record.get("proxied", False)),
        "ttl": int(record.get("ttl", 1) or 1),
    }
    if record.get("record_type") == "MX":
        spec["priority"] = int(record.get("priority", 0) or 0)
    return spec


def _dns_record_identity(spec: dict[str, Any]) -> tuple[str, ...]:
    """What makes this record itself and not its neighbor.

    Cloudflare's own record id would be the obvious answer and is the wrong one
    here: a declaration authored in HQ has never had one, so identity has to be
    something both a live record and a freshly typed form can produce. The tuple
    a zone file would use (name, type, value) is that, and it is unique
    because Cloudflare rejects an exact duplicate of all three.
    """

    name = normalized_hostname(spec.get("name", ""))
    zone = normalized_hostname(spec.get("zone", ""))
    record_type = str(spec.get("record_type", "")).strip().upper()
    content = normalized_record_content(record_type, str(spec.get("content", "")))
    if not (zone and name and record_type and content):
        return ()
    return (zone, name, record_type, content)


def caa_parts(content: str) -> tuple[int, str, str] | None:
    """A CAA value as its three parts, or None if it is not one.

    Cloudflare returns a CAA record as one formatted string and accepts it only
    as three fields. HQ stores the string, because that is what a zone file shows
    and what an operator recognizes, and splits it here, once, for the
    validator, the canonicalizer and the controller.
    """

    parsed = re.match(_CAA_VALUE_PARTS, str(content))
    if not parsed:
        return None
    return int(parsed.group(1)), parsed.group(2), parsed.group(3)


def normalized_record_content(record_type: str, content: str) -> str:
    """One spelling of a value, so desired and observed can be compared.

    Identity (is a live record one HQ declares) and the reconciler (does it need
    changing) both import it from here, so the two cannot disagree. Each rule is
    one Cloudflare imposes, a way for a record to report as drifted against
    itself.
    """

    value = str(content).strip()
    if record_type == "TXT":
        value = _txt_strings(value)
    # A hostname is case-insensitive and comes back lowercased.
    if record_type in {"CNAME", "MX"}:
        value = normalized_hostname(value)
    # A CAA value is re-emitted with single spaces.
    if record_type == "CAA":
        parts = caa_parts(value)
        if parts:
            flags, tag, target = parts
            value = f'{flags} {tag} "{target}"'
    return value


# The most bytes one TXT character-string holds (RFC 1035); Cloudflare splits a
# longer one into strings of this many.
_TXT_STRING_BYTES = 255


def _txt_strings(value: str) -> str:
    """A TXT value as the quoted strings Cloudflare stores it as.

    A value comes back quoted whether or not it was sent that way, and one
    string over 255 bytes comes back split, never inside a character. A value
    already written as several strings is kept as written.
    """

    if value.startswith('"') and value.endswith('"'):
        inner = value[1:-1]
        if len(value) < 2 or '"' in inner:
            return value
        value = inner
    encoded = value.encode()
    strings = []
    while True:
        cut = min(len(encoded), _TXT_STRING_BYTES)
        # A continuation byte (10xxxxxx) is inside a character: cut before it.
        while cut < len(encoded) and encoded[cut] & 0xC0 == 0x80:
            cut -= 1
        strings.append(encoded[:cut].decode())
        encoded = encoded[cut:]
        if not encoded:
            return " ".join(f'"{string}"' for string in strings)


def _dns_record_key_hint(spec: dict[str, Any]) -> str:
    """A name an operator would recognize on a list of declarations.

    The record type is in it because a name usually has more than one record and
    "example-com" would collide with itself four times over on a zone apex.
    """

    name = normalized_hostname(spec.get("name", ""))
    record_type = str(spec.get("record_type", "")).strip().lower()
    return f"{name}-{record_type}"


def _dns_record_removal_note(spec: dict[str, Any]) -> str:
    record_type = DNS_RECORD_TYPES_BY_ID.get(str(spec.get("record_type", "")).upper())
    return record_type.removal_impact if record_type else ""


def _zone_identity(spec: dict[str, Any]) -> tuple[str, ...]:
    zone = normalized_hostname(spec.get("zone", ""))
    return (zone,) if zone else ()


def _dns_record_name(spec: dict[str, Any]) -> str:
    """A record by its name and, for an address or an alias, where it
    points; any other by its name and type."""

    name = normalized_hostname(spec.get("name", ""))
    record_type = str(spec.get("record_type", "")).strip().upper()
    if record_type in ("A", "AAAA", "CNAME") and spec.get("content"):
        return f"{name}{LEADS_TO}{spec['content']}"
    return f"{name} {record_type}".strip()


def _zone_key_hint(spec: dict[str, Any]) -> str:
    return normalized_hostname(spec.get("zone", ""))


def _zone_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    """What HQ holds about this domain that is not said better elsewhere.

    Record summaries (MX, SPF, DMARC, CAA) come from
    `application.zone_insights` on the domain page; a readout has no database.
    """

    del spec
    return (ReadoutRow("Served by", "", str(status.get("connection_ref", "")), ()),)


def _zone_from_record(record: dict[str, Any]) -> dict[str, Any]:
    return {"zone": record.get("zone", "")}


def _public_dns_applies(context: NameContext) -> str:
    """Whether any connected account holds a zone this name could live in.

    A `.home.arpa` name has no public zone, so offering to publish it proposes a
    call Cloudflare will refuse; the credential already reported the zones it
    may edit. Silent until something has swept, or one missed sweep would look
    like a deliberate restriction on every name.
    """

    if not context.swept or context.public_zone:
        return ""
    return "No connected DNS account manages this name's zone."


def _dns_record_seed(context: NameContext) -> dict[str, Any]:
    # The registrable domain, guessed from the last two labels. A seed, not a
    # decision: it is offered in an editable field because a zone is not always
    # the last two labels, and being wrong here is visible and one keystroke to
    # correct.
    # The zone a connected credential actually holds, when one does. Falling
    # back to the last two labels, which is right for most names and wrong for
    # every co.uk: a guess worth making only when there is nothing better.
    labels = context.hostname.split(".")
    zone = context.public_zone or (".".join(labels[-2:]) if len(labels) > 2 else context.hostname)
    return {"name": context.hostname, "zone": zone}


DNS_RECORD = ProviderSpec(
    DNS_RECORD_KIND,
    "A DNS record anyone on the internet can look up.",
    CloudflareDNSRecordSpec,
    actions={
        "reconcile": applies(automatic=True),
        "delete": applies(),
    },
    label="Public DNS record",
    applies=_public_dns_applies,
    connection_providers=("cloudflare_api",),
    advanced_fields=("priority", "ttl"),
    public_effect=True,
    facet="dns",
    hostnames=_dns_record_hostnames,
    seed=_dns_record_seed,
    answers=_dns_record_answers,
    readout=_dns_record_readout,
    _from_record=_dns_record_from_record,
    # How a reconcile finds the record again after its name or value changes.
    provider_id="record_id",
    fronts=lambda spec: bool(spec.get("proxied")),
    slot=lambda spec: str(spec.get("record_type", "")).upper(),
    sample_record={
        "zone": "example.com",
        "name": "www.example.com",
        "record_type": "A",
        "content": "203.0.113.10",
        "ttl": 300,
        "proxied": False,
        "priority": None,
    },
    choices="hq.platform.application.provider_choices:dns_record",
    identity=_dns_record_identity,
    key_hint=_dns_record_key_hint,
    name=_dns_record_name,
    origin=_dns_record_origin,
    created_from="zone",
    removal_note=_dns_record_removal_note,
)

ZONE = ProviderSpec(
    ZONE_KIND,
    "A domain HQ manages. HQ changes records only in domains added here.",
    CloudflareZoneSpec,
    actions={
        "reconcile": locked("A domain has no settings to apply."),
    },
    label="Domain",
    fixed_fields=("zone",),
    stands_for=lambda _key, spec: ("zone", str(spec.get("zone", ""))),
    home=lambda resource: named_page("zones:detail", resource, "zone"),
    console=lambda record: cloudflare_dashboard(record, str(record.get("zone", ""))),
    connection_providers=("cloudflare_api",),
    public_effect=True,
    hostnames=None,
    readout=_zone_readout,
    _from_record=_zone_from_record,
    observed_fields=("connection_ref",),
    sample_record={"zone": "example.com", "connection_ref": "example-api"},
    choices="hq.platform.application.provider_choices:zone",
    identity=_zone_identity,
    key_hint=_zone_key_hint,
    name=_zone_key_hint,
    declaration_only=True,
    contains=(DNS_RECORD_KIND, "zone", "zone"),
    parts=(
        ReadingPart("posture", "Zone TLS posture", (Cloudflare.ZONE_SETTINGS_READ,), "cloudflare_api"),
        ReadingPart("registration", "Domain registration", (Cloudflare.REGISTRAR_DOMAINS_READ,), "cloudflare_api"),
    ),
)

CONTACT_INBOX_KIND = "cloudflare.contact_inbox"
# How many changes may wait for the controller at once. A change leaves the
# declaration once the reading shows it applied, so this is a backlog the
# controller has not caught up with, never a history.
CONTACT_CHANGES_LIMIT = 200
# The longest a review's assignee and notes may be.
ASSIGNEE_LENGTH = 120
NOTES_LENGTH = 10000


class SubmissionStatus(TonedChoices):
    """The statuses the contact form's table holds a message in, each in the
    tone its pill takes: a message nobody has read waits on someone."""

    UNREAD = "unread", Tone.ATTENTION, "Unread"
    READ = "read", Tone.NEUTRAL, "Read"
    REPLIED = "replied", Tone.GOOD, "Replied"
    ARCHIVED = "archived", Tone.NEUTRAL, "Archived"
    SPAM = "spam", Tone.NEUTRAL, "Spam"


ContactStatus = Annotated[str, Choices(SubmissionStatus.choices)]


class ContactReview(ProviderModel):
    id: int = Field(ge=1, title="Message")
    status: ContactStatus = Field(title="Status")
    assigned_to: str = Field(default="", max_length=ASSIGNEE_LENGTH, title="Assigned to")
    admin_notes: str = Field(default="", max_length=NOTES_LENGTH, title="Notes")


class ContactInboxSpec(ProviderModel):
    """Changes to a site's contact messages that the controller has yet to apply.

    The messages live in a D1 database the public site writes to. HQ holds no
    credential for it: the cloudflare_api connection reads them and applies
    these changes, each one idempotent, so applying the list again changes
    nothing.
    """

    connection_ref: ConnectionRef = Field(title="Connection")
    account_id: RequiredText = Field(max_length=64, title="Account")
    database_id: RequiredText = Field(max_length=64, title="Database")
    reviews: tuple[ContactReview, ...] = Field(default=(), max_length=CONTACT_CHANGES_LIMIT, title="Reviews")
    deletions: tuple[Annotated[int, Field(ge=1)], ...] = Field(
        default=(), max_length=CONTACT_CHANGES_LIMIT, title="Deletions"
    )


def _contact_inbox_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    del status
    return (
        ReadoutRow("Reviews waiting", str(len(spec.get("reviews") or ())), "", ("reviews",)),
        ReadoutRow("Deletions waiting", str(len(spec.get("deletions") or ())), "", ("deletions",)),
    )


CONTACT_INBOX = ProviderSpec(
    CONTACT_INBOX_KIND,
    "Changes you make to contact form messages, applied through the Cloudflare API connection.",
    ContactInboxSpec,
    actions={"reconcile": applies(automatic=True)},
    label="Contact inbox",
    home=lambda _resource: reverse("contacts:list"),
    connection_providers=("cloudflare_api",),
    hostnames=None,
    readout=_contact_inbox_readout,
    name=lambda _spec: "Contact inbox",
    key_hint=lambda _spec: "contact-inbox",
    created_from="contacts",
    unobserved_reason="Messages shows the messages. This record holds only your changes to them.",
    removal_gap="Changes to messages are made on Messages.",
    # Reviews carry the operator's notes on what people sent; only Messages,
    # under the contacts capability, shows them.
    withheld=True,
)

ZONE_TLS_KIND = "cloudflare.zone_tls"


class CloudflareZoneTLSSpec(ProviderModel):
    """The TLS settings HQ holds a domain to."""

    zone: Annotated[RequiredText, Describe(api="The domain, e.g. example.com.")] = Field(max_length=253, title="Domain")
    ssl: Annotated[SSLMode, Describe(api="The encryption mode HQ sets.")] = Field(title="Encryption mode")
    min_tls_version: Annotated[TLSVersion, Describe(api="The lowest TLS version HQ sets the domain to accept.")] = (
        Field(title="Minimum TLS version")
    )


ZONE_TLS = ProviderSpec(
    ZONE_TLS_KIND,
    "The TLS settings HQ holds a domain to.",
    CloudflareZoneTLSSpec,
    actions={"reconcile": applies(automatic=True)},
    label="Domain TLS settings",
    connection_providers=("cloudflare_api",),
    public_effect=True,
    # What every visitor's connection is held to, so each change waits for a person.
    requires_approval=True,
    hostnames=None,
    identity=lambda spec: (normalized_hostname(str(spec["zone"])),),
    key_hint=lambda spec: f"{spec.get('zone', '')}-tls".replace(".", "-"),
    name=lambda spec: f"TLS settings of {spec.get('zone', '')}",
    # Forgetting it leaves the domain as it is.
    declaration_only=True,
    unobserved_reason="Its apply reads the domain's TLS settings.",
)

WORKERS_DEV_KIND = "cloudflare.workers_dev"


class CloudflareWorkersDevSpec(ProviderModel):
    """A Worker HQ keeps off its workers.dev address and Preview URLs, so it
    answers only at its custom domains."""

    account_id: Annotated[RequiredText, Describe(api="The Cloudflare account the Worker runs in.")] = Field(
        max_length=64, title="Account"
    )
    worker: Annotated[RequiredText, Describe(api="The Worker's script name.")] = Field(max_length=255, title="Worker")


class CloudflareWorkersDevStatus(ProviderModel):
    """Whether the Worker answers at its workers.dev address and at Preview URLs, as its apply left it."""

    enabled: Annotated[bool, Describe(api="Whether it answers at its workers.dev address.")] = False
    previews_enabled: Annotated[bool, Describe(api="Whether its versions answer at Preview URLs.")] = False


WORKERS_DEV = ProviderSpec(
    WORKERS_DEV_KIND,
    "A Worker HQ keeps off workers.dev, so it answers only at its custom domains.",
    CloudflareWorkersDevSpec,
    actions={"reconcile": applies(automatic=True)},
    label="Worker held to its domains",
    connection_providers=("cloudflare_api",),
    public_effect=True,
    # A second public address of the Worker, so each change waits for a person.
    requires_approval=True,
    hostnames=None,
    identity=lambda spec: (str(spec["account_id"]), str(spec["worker"])),
    key_hint=lambda spec: f"{spec.get('worker', '')}-workers-dev",
    name=lambda spec: f"{spec.get('worker', '')} off workers.dev",
    # Forgetting it leaves the Worker as it is; nothing reopens it.
    declaration_only=True,
    unobserved_reason="Its apply reads the Worker's workers.dev address and Preview URLs.",
    status_type=CloudflareWorkersDevStatus,
)

ACCESS_NAMES_KIND = "cloudflare.access_names"


class CloudflareAccessNamesSpec(ProviderModel):
    """Names HQ takes off one Access application, each one nothing answers at."""

    account_id: Annotated[RequiredText, Describe(api="The Cloudflare account the application is in.")] = Field(
        max_length=64, title="Account"
    )
    app_id: Annotated[RequiredText, Describe(api="The Access application's ID.")] = Field(
        max_length=64, title="Application"
    )
    removed: Annotated[
        tuple[Annotated[RequiredText, Field(max_length=253)], ...],
        Describe(api="The hostnames taken off its destinations."),
    ] = Field(min_length=1, max_length=50, title="Names removed")


class CloudflareAccessNamesStatus(ProviderModel):
    """The names the application's destinations hold, as its apply left them."""

    names: Annotated[tuple[str, ...], Describe(api="The hostnames its destinations name after the apply.")] = ()


ACCESS_NAMES = ProviderSpec(
    ACCESS_NAMES_KIND,
    "Names HQ takes off a Cloudflare Access application, each one nothing answers at.",
    CloudflareAccessNamesSpec,
    # Applied once, when asked: a name routed again later is behind its gate
    # again, and nothing standing takes it off a second time.
    actions={"reconcile": applies()},
    label="Access application names",
    connection_providers=("cloudflare_api",),
    # Its application is what stands in front of a name.
    requires_approval=True,
    hostnames=None,
    identity=lambda spec: (str(spec["account_id"]), str(spec["app_id"])),
    key_hint=lambda spec: f"access-{spec.get('app_id', '')}"[:60],
    name=lambda spec: f"Names off Access application {spec.get('app_id', '')}",
    declaration_only=True,
    ends_with="reconcile",
    unobserved_reason="Its apply reads the application's destinations.",
    status_type=CloudflareAccessNamesStatus,
)

DEFINITIONS = (DNS_RECORD, ZONE, CONTACT_INBOX, ZONE_TLS, WORKERS_DEV, ACCESS_NAMES)
OBSERVATIONS = readings.OBSERVATIONS

SHARED = (
    SharedValue(
        "CloudflareWorkersDevSpec",
        CloudflareWorkersDevSpec,
        "A cloudflare.workers_dev declaration: the Worker kept off workers.dev.",
    ),
    SharedValue(
        "CloudflareWorkersDevStatus",
        CloudflareWorkersDevStatus,
        "What a cloudflare.workers_dev apply leaves.",
        mode="validation",
    ),
    SharedValue(
        "CloudflareAccessNamesSpec",
        CloudflareAccessNamesSpec,
        "A cloudflare.access_names declaration: the names taken off an Access application.",
    ),
    SharedValue(
        "CloudflareAccessNamesStatus",
        CloudflareAccessNamesStatus,
        "What a cloudflare.access_names apply leaves.",
        mode="validation",
    ),
    SharedValue(
        "CloudflareZoneTLSSpec",
        CloudflareZoneTLSSpec,
        "A cloudflare.zone_tls declaration: the TLS settings its reconcile holds a domain to.",
    ),
    SharedValue(
        "CloudflareCAAValue",
        Annotated[str, Field(pattern=_CAA_VALUE_PARTS)],
        "A CAA record's content as flags, tag and quoted value (the three groups). HQ "
        "validates a declared CAA record with it and both sides take the content apart "
        "with it.",
    ),
    SharedValue(
        "WorkerAnswersDataset",
        (readings.ANSWERS_DATASET,),
        "The Analytics Engine dataset HQ's events Worker writes each request it answers to, "
        "its route's path the first blob and its status the first double. The controller "
        "counts it for a Worker whose serving version binds it.",
    ),
)


# Where a Cloudflare token is created and its permissions edited.
_TOKENS = "https://dash.cloudflare.com/profile/api-tokens"


def _grant(
    _records: tuple[Mapping[str, Any], ...],
    _registered: tuple[Mapping[str, Any], ...],
    missing: tuple[Permission, ...],
    surplus: tuple[str, ...],
) -> Granted:
    """Cloudflare's step for ``missing`` and ``surplus``: a token's
    permissions are edited on the token itself, under My Profile, API Tokens,
    each group in a policy of its level's kind."""

    added = tuple((permission.group, permission.level) for permission in missing if isinstance(permission, Cloudflare))
    removed = tuple((group, level.removesuffix(")")) for group, _, level in (name.rpartition(" (") for name in surplus))
    edits = [
        f"{verb} {_in_policies(groups, where)}"
        for verb, where, groups in (("add", "in", added), ("remove", "from", removed))
        if groups
    ]
    return Granted(
        f"On the token under My Profile, API Tokens, {get_text_list(edits, 'and')}, then save.",
        (("Open API Tokens", _TOKENS),),
    )


def _in_policies(groups: tuple[tuple[str, str], ...], where: str) -> str:
    """Each group with the kind of policy it is in, by level: "DNS Write in a Zone policy"."""

    by_level: dict[str, list[str]] = {}
    for group, level in groups:
        by_level.setdefault(level, []).append(group)
    return "; ".join(
        f"{get_text_list(names, 'and')} {where} {_POLICY[level]} policy" for level, names in by_level.items()
    )


# The kind of policy the token's page grants a group of each level in.
_POLICY = {"user": "a User", "account": "an Account", "zone": "a Zone"}


# The bootstrap token that may create and edit API tokens, held on its item as a connection holds its own.
_BOOTSTRAP = (("CLOUDFLARE_BOOTSTRAP_TOKEN", "API_TOKEN"),)
# Adds to the connection's token, by its id, what HQ asks and it lacks, and takes
# back each write HQ does not use.
_EXTENDER = Extender(task="mint:cloudflare", bootstrap=_BOOTSTRAP, id_flag="--token", act_flag="--apply")


# The connection this provider's credential arrives through, beside its kinds:
# admitting the module admits both.
CONNECTIONS = {
    "cloudflare_api": ConnectionKind(
        "Cloudflare API",
        "scoped",
        API_TOKEN,
        create="A custom API token in the Cloudflare dashboard, under My Profile, API Tokens.",
        create_url=_TOKENS,
        # Changing a contact message's status, notes or presence (the
        # cloudflare.contact_inbox declaration), a domain's DNS records and
        # the ACME challenges a certificate order writes there, and a
        # domain's TLS settings (its cloudflare.zone declaration), a Worker's
        # workers.dev switches (cloudflare.workers_dev) and the names on an
        # Access application (cloudflare.access_names).
        writes=(
            Cloudflare.ACCESS_APPS_AND_POLICIES_WRITE,
            Cloudflare.D1_EDIT,
            Cloudflare.DNS_WRITE,
            Cloudflare.WORKERS_SCRIPTS_WRITE,
            Cloudflare.ZONE_READ,
            Cloudflare.ZONE_SETTINGS_WRITE,
        ),
        grants=listed(readings.API_TOKEN_KIND, "granted", Cloudflare, grant=_grant, extender=_EXTENDER),
        gives="Your domains and their public DNS records, your site's visits and contact-form messages, its tunnels, Access apps and Workers.",
        minter=Minter(
            task="mint:cloudflare",
            stores=(("--store", "API_TOKEN"),),
            bootstrap=_BOOTSTRAP,
            account_flag="--account",
        ),
        observes=(
            Observes(
                name="analytics.read",
                label="Site analytics",
                summary=(
                    "Reads site traffic (pages, referrers, countries, devices, "
                    "browsers, operating systems) and Core Web Vitals."
                ),
                subject_resource="analytics",
                requires=(Cloudflare.ACCOUNT_ANALYTICS_READ,),
            ),
        ),
    ),
    # The host's listener alone is lent it (hq-host controller --events): the
    # Worker's socket address (wss://, ending /socket) and the SOCKET_TOKEN
    # its deploy sets, which opens that socket and nothing else.
    "cloudflare_events": ConnectionKind(
        "Cloudflare inbound events",
        "scoped",
        API_TOKEN,
        create="A random token, set as the inbound-events Worker's SOCKET_TOKEN secret by its deploy.",
        create_url="https://developers.cloudflare.com/workers/configuration/secrets/",
        gives="Your providers' events as they happen, so what changed is read in seconds.",
        observes=(
            Observes(
                name="inbound_events.hear",
                label="Provider events",
                summary="Hears each event your providers send the inbound-events Worker, as it arrives.",
                subject_resource="inbound_events",
            ),
        ),
        hears="worker",
    ),
}

# Cloudflare's notifications on what HQ reads of the account, each alert type in words
# by its alert_type (the Alerting API's alert types,
# https://developers.cloudflare.com/api/resources/alerting/), making its reading
# due and the alert history's, which has a row for it. Worker Issues alerts as
# workers_observability_real_time_issue; the vendored spec's pin predates it.
_ALERTED = {
    "universal_ssl_event_type": ("Universal certificate", (readings.EDGE_CERTIFICATE_KIND,)),
    "dedicated_ssl_certificate_event_type": ("Advanced certificate", (readings.EDGE_CERTIFICATE_KIND,)),
    "access_custom_certificate_expiration_type": (Phrase("Access mTLS certificate expiring", Tone.ATTENTION), ()),
    "expiring_service_token_alert": (
        Phrase("Access service token expiring", Tone.ATTENTION),
        (readings.ACCESS_SERVICE_TOKEN_KIND,),
    ),
    "tunnel_health_event": ("Tunnel health", (readings.TUNNEL_KIND,)),
    "tunnel_update_event": ("Tunnel created or deleted", (readings.TUNNEL_KIND,)),
    "workers_observability_real_time_issue": (Phrase("Worker issue", Tone.ATTENTION), (readings.WORKER_KIND,)),
}
INBOUND = {
    "cloudflare_api": InboundSpec(
        {event: (*kinds, readings.ALERT_KIND) for event, (_words, kinds) in _ALERTED.items()},
        named={event: words for event, (words, _kinds) in _ALERTED.items()},
        path="/cloudflare",
        # A generic webhook carries the destination's secret itself in
        # cf-webhook-auth (developers.cloudflare.com, Notifications, Configure
        # webhooks), signing nothing.
        scheme=SignatureScheme("cf-webhook-auth", form="shared-secret"),
        # One JSON object per notification, its type at alert_type
        # (Notifications, Webhook payload schema), and none on the test
        # message a destination is saved with.
        event_pointer="/alert_type",
        unnamed_event="test",
        subject_pointer="/account_id",
        secret_binding="CLOUDFLARE_WEBHOOK_SECRET",  # noqa: S106 - the Worker secret's name, never its value
        # Cloudflare states no cap; a notification is a few kilobytes.
        max_body_bytes=1024 * 1024,
    ),
}
