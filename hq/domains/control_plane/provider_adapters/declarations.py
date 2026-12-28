"""What HQ records and nothing reconciles: ranges, authorities, machines, targets.

Each is declaration-only. Nothing sweeps a network range or an offline root,
nothing inventories a printer, and how a place takes a certificate is a fact
about the place that no provider reports.
"""

from typing import Annotated, Any, Literal, override

from django.urls.converters import StringConverter
from pydantic import Field, GetJsonSchemaHandler, WithJsonSchema, field_validator, model_validator
from pydantic_core import CoreSchema

from hq.platform.application.absence import NoneHeld
from hq.platform.application.command_fields import Names, Reason, RequiredText, checked
from hq.platform.application.describe import Describe
from hq.platform.application.stored_columns import IPV4, IPV6
lazy from hq.platform.application.entity_links import entity_link, record_name
lazy from hq.platform.application.infrastructure import enabled_resources
lazy from hq.platform.application.moments import stamp_day

from ..connection_shapes import SERVICE_ACCOUNT, SSH_TRANSPORT, ConnectionRef
from ..provider_spec import (
    SAVED_ONLY,
    ConnectionKind,
    ProviderModel,
    ProviderSpec,
    ReadoutRow,
    expiry_phrase,
    key_from,
    locked,
    named_page,
)
from ..works_with import WorksWith

NETWORK_KIND = "network"
AUTHORITY_KIND = "pki.authority"
MACHINE_KIND = "machine"
DELIVERY_TARGET_KIND = "tls.delivery_target"


# An address, or a network with its prefix length, as ``ipaddress`` reads one.
_CIDR = rf"^(?:{IPV4}(?:/(?:3[0-2]|[12]?[0-9]))?|{IPV6}(?:/(?:12[0-8]|1[01][0-9]|[1-9]?[0-9]))?)$"


class NetworkSpec(ProviderModel):
    """A range of addresses this estate is built on, and what it means.

    Declared, because nothing sweeps a network. HQ learns addresses from the
    things that answer at them (a container's published port, a device's
    tailnet address) and never learns what range they belong to or what that
    range implies. An address on the LAN and one on the tailnet are reachable
    by different people, and only the ranges say which is which.
    """

    name: Annotated[RequiredText, Describe(api="A short name for this range.")] = Field(
        max_length=120,
        title="Name",
    )
    cidr: RequiredText = Field(
        max_length=64,
        pattern=_CIDR,
        title="Range",
        description="The range in CIDR form, e.g. 198.51.100.0/24.",
    )
    gateway: Annotated[str, Describe(api="The range's router, if it has one.")] = Field(
        default="",
        max_length=64,
        title="Gateway",
    )
    purpose: Annotated[str, Describe(api="One line. What uses this range.")] = Field(
        default="",
        max_length=300,
        title="Purpose",
    )


_EXPIRES_ON = Reason("expires_on_day", "must be an ISO date, such as 2036-05-02, or blank")


class CertificateAuthoritySpec(ProviderModel):
    """A certificate authority this estate trusts, and where its key lives.

    Not `tls.certificate`: that is a certificate HQ renews and installs. This is
    the authority a certificate was issued *by*, including one HQ can never
    reach, because the whole point of an offline root is that nothing can. An
    authority nothing sweeps still has an expiry, and an expiry nobody is
    watching is the failure this records.
    """

    name: Annotated[RequiredText, Describe(api="The issuer name, as it appears in certificates.")] = Field(
        max_length=160,
        title="Authority",
    )
    covers: str = Field(
        default="",
        max_length=300,
        title="Issues",
        description="The certificates it signs.",
    )
    expires_on: Annotated[str, WithJsonSchema({"anyOf": [{"const": ""}, {"type": "string", "format": "date"}]})] = (
        Field(
            default="",
            max_length=10,
            title="Expires",
            description="Blank if it does not expire.",
        )
    )
    key_location: Annotated[str, Describe("Never paste the key.", api="Where the private key is stored.")] = Field(
        default="",
        max_length=300,
        title="Key location",
    )
    issued_with: Annotated[str, Describe("The signing tool.")] = Field(
        default="",
        max_length=160,
        title="Issued with",
    )

    @field_validator("expires_on")
    @classmethod
    @checked
    def a_real_date(cls, value: str) -> str:
        if value and stamp_day(value) is None:
            raise _EXPIRES_ON.refused()
        return value


class MachineSpec(ProviderModel):
    """A machine HQ should know about, whether or not it can reach one.

    Most machines need no declaration: a swept Portainer names the ones it
    manages, and a connection names what it points at. This is for the rest
    (the printer, the offline CA, the phone) and for saying what an address
    belongs to, which is the difference between a proxy forwarding to a machine
    and a proxy forwarding into the dark.
    """

    # The machine page's `<str:name>` converter: a name it cannot route to
    # would be a machine with no page.
    name: RequiredText = Field(
        max_length=160,
        pattern=rf"^{StringConverter.regex}$",
        title="Name",
        description="No slashes.",
    )
    role: Annotated[str, Describe(api="One line. Shown wherever the machine is listed.")] = Field(
        default="",
        max_length=200,
        title="Purpose",
    )
    addresses: Annotated[
        list[str], Describe(api="Its IP addresses. A route or record that points to one links to this machine.")
    ] = Field(
        default_factory=list,
        title="Addresses",
    )


class TLSDeliveryTargetSpec(ProviderModel):
    """One place a certificate can be installed, and how it arrives there.

    What a target needs (the names a cPanel account hosts, the item a
    password manager keeps it in) is true of every certificate it will ever serve, so it is stated
    once here instead of on each certificate that installs there.
    """

    # Flat rather than a union per kind, because the form an operator fills is
    # generated from this model's fields: a union has none, and the three shapes
    # differ by one or two fields each. A ``onepassword`` target receives no
    # certificate: a password manager is where an operator already looks up a
    # credential and when it runs out, so a certificate is *recorded* there,
    # declared and listed like any target, carrying no material
    # (``OnePasswordPublication``).
    kind: Annotated[
        Literal["caddy", "cpanel", "onepassword"], Describe(api="Sets how the certificate is delivered and verified.")
    ] = Field(
        title="Type",
    )
    connection_ref: Annotated[ConnectionRef, Describe(api="The connection HQ uses to reach this target.")] = Field(
        title="Connection",
    )
    name: Annotated[
        RequiredText, Describe(api="The certificate's name on the target, used only by `certificate_resource`.")
    ] = Field(
        max_length=160,
        title="Name at target",
    )
    # A certificate record's key, so a page names the record in its place.
    certificate_resource: Annotated[
        str, Names("infrastructure"), Describe(api="The certificate that uses the name above. Blank if none.")
    ] = Field(
        default="",
        max_length=160,
        title="Certificate using this name",
    )
    verify_domains: Annotated[
        list[str],
        Describe(
            "Blank checks every name it covers.", api="HQ connects to each to confirm it serves the new certificate."
        ),
    ] = Field(
        default_factory=list,
        title="Check these names",
    )
    install_domains: list[str] = Field(
        default_factory=list,
        title="Install only on the sites serving these names",
        description=("cPanel only. Blank installs on every site that serves a checked name."),
    )
    vault: str = Field(
        default="",
        max_length=160,
        title="Vault",
        description="1Password only.",
    )
    item: Annotated[
        str, Describe("1Password only. An existing item.", api="HQ writes the certificate's details to it.")
    ] = Field(
        default="",
        max_length=160,
        title="Item",
    )

    @model_validator(mode="after")
    @checked
    def kind_decides_which_settings_apply(self) -> TLSDeliveryTargetSpec:
        # Refused rather than ignored. A vault typed against a Caddy target
        # would sit there looking configured while nothing ever read it.
        for field_name, kind in _ONLY_FOR:
            if getattr(self, field_name) and self.kind != kind:
                raise _ONLY_FOR_REASONS[field_name].refused()
        for kind, needed in _NEEDS.items():
            if self.kind == kind and not all(getattr(self, field_name) for field_name in needed):
                raise _NEEDS_REASONS[kind].refused()
        # Nothing is served here, so there is nothing to connect to and check.
        # Refused rather than ignored, for the same reason as the rest: a name
        # typed here would read as verified and never be probed.
        if self.kind in _SERVES_NOTHING and self.verify_domains:
            raise _SERVES_NOTHING_REASONS[self.kind].refused()
        return self

    @classmethod
    @override
    def __get_pydantic_json_schema__(cls, schema: CoreSchema, handler: GetJsonSchemaHandler) -> dict[str, Any]:
        declared: dict[str, Any] = handler(schema)
        handler.resolve_ref_schema(declared)["anyOf"] = [_target_of(kind) for kind in _KIND_LABELS]
        return declared


# Each setting that applies to one kind of target alone, what each kind needs
# filled, and the kinds that serve nothing to check.
_ONLY_FOR = (
    ("install_domains", "cpanel"),
    ("vault", "onepassword"),
    ("item", "onepassword"),
)
_NEEDS = {"onepassword": ("vault", "item")}
_SERVES_NOTHING = ("onepassword",)
_KIND_LABELS = {"caddy": "Caddy", "cpanel": "cPanel", "onepassword": "1Password"}


def _title(name: str) -> str:
    return (TLSDeliveryTargetSpec.model_fields[name].title or name).lower()


def _needs(kind: str) -> str:
    named = (f"{'an' if title[0] in 'aeiou' else 'a'} {title}" for title in map(_title, _NEEDS[kind]))
    return f"is a {_KIND_LABELS[kind]} target, which needs {' and '.join(named)}"


_ONLY_FOR_REASONS = {
    name: Reason(f"tls_target_{name}", f"sets {_title(name)}, which only a {_KIND_LABELS[kind]} target takes")
    for name, kind in _ONLY_FOR
}
_NEEDS_REASONS = {kind: Reason(f"tls_target_{kind}_needs", _needs(kind)) for kind in _NEEDS}
_SERVES_NOTHING_REASONS = {
    kind: Reason(
        f"tls_target_{kind}_checked", f"names a name to check, which a {_KIND_LABELS[kind]} target never serves"
    )
    for kind in _SERVES_NOTHING
}
# A setting left unset, by what it holds.
_UNSET: dict[Any, dict[str, Any]] = {str: {"maxLength": 0}, list[str]: {"maxItems": 0}}


def _target_of(kind: str) -> dict[str, Any]:
    """What ``kind_decides_which_settings_apply`` holds a target of ``kind``
    to, as a schema branch beside the spec's fields."""

    fields = TLSDeliveryTargetSpec.model_fields
    unset = [name for name, only in _ONLY_FOR if only != kind]
    unset += ["verify_domains"] if kind in _SERVES_NOTHING else []
    needed = _NEEDS.get(kind, ())
    properties: dict[str, Any] = {"kind": {"const": kind}}
    properties |= {name: _UNSET[fields[name].annotation] for name in unset}
    properties |= {name: {"minLength": 1} for name in needed}
    return {"properties": properties, "required": ["kind", *needed]}


def _network_key_hint(spec: dict[str, Any]) -> str:
    return key_from(spec.get("name", ""))


def _network_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    """What was declared. Nothing sweeps a range, so nothing is observed."""

    del status
    return (
        ReadoutRow("Range", "", str(spec.get("cidr", "")), ("cidr",)),
        ReadoutRow("Gateway", "", str(spec.get("gateway", "")) or NoneHeld("gateway").words, ("gateway",)),
        ReadoutRow("Purpose", "", str(spec.get("purpose", "")), ("purpose",)),
    )


def _authority_key_hint(spec: dict[str, Any]) -> str:
    return key_from(spec.get("name", ""))


def _authority_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    """What was declared, and how long it has left.

    The expiry is the reason this record exists, so it is phrased as the time
    remaining rather than as the date: a date ten years out reads as "fine"
    at a glance for nine of them.
    """

    del status
    expires = str(spec.get("expires_on", ""))
    return (
        ReadoutRow("Issues", "", str(spec.get("covers", "")), ("covers",)),
        ReadoutRow("Expiry", "", expiry_phrase(expires) if expires else "Does not expire", ("expires_on",)),
        ReadoutRow("Key location", "", str(spec.get("key_location", "")), ("key_location",)),
        ReadoutRow("Issued with", "", str(spec.get("issued_with", "")), ("issued_with",)),
    )


def _machine_key_hint(spec: dict[str, Any]) -> str:
    return str(spec.get("name", ""))


def _machine_readout(spec: dict[str, Any], _status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    """What was declared. Whether it answers is the machine page's to say."""

    return (
        ReadoutRow("Purpose", "", str(spec.get("role", "")), ("role",)),
        ReadoutRow("Addresses", "", ", ".join(spec.get("addresses", ())), ("addresses",)),
    )


def _delivery_target_name(spec: dict[str, Any]) -> str:
    """What a target is called: the certificate it takes, by that record's
    name, on the connection that reaches it ("*.example.com on Edge")."""

    key = str(spec.get("certificate_resource") or "")
    certificate = next((each for each in enabled_resources() if each.key == key), None) if key else None
    named = record_name(certificate.kind, certificate.spec or {}, key) if certificate else str(spec.get("name", ""))
    return f"{named} on {entity_link('connection', str(spec.get('connection_ref', ''))).label}"


def _delivery_target_key_hint(spec: dict[str, Any]) -> str:
    return str(spec.get("connection_ref", ""))


def _delivery_target_readout(spec: dict[str, Any], _status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    """What was declared about this target. Nothing here is observed.

    A target is a statement about how a place takes a certificate, so there is
    no drift to show: the certificates installed here are what get reconciled,
    and each reports its own arrival.
    """

    settings = {
        "cpanel": ("Installs", ", ".join(spec.get("install_domains", ())), ("install_domains",)),
        "onepassword": (
            "Recorded in",
            " in ".join(part for part in (spec.get("item", ""), spec.get("vault", "")) if part),
            ("item", "vault"),
        ),
    }.get(str(spec.get("kind", "")))
    # Named first because the list beside this shows only the first row, and
    # the name a certificate goes by at the target is the thing an operator
    # recognizes: the key already says which connection it is.
    rows = [
        ReadoutRow("Name at target", "", str(spec.get("name", "")), ("name",)),
        ReadoutRow("Type", "", _KIND_LABELS.get(spec.get("kind", ""), ""), ("kind",)),
        ReadoutRow("Connection", "", str(spec.get("connection_ref", "")), ("connection_ref",)),
        ReadoutRow(
            "Name used by",
            "",
            str(spec.get("certificate_resource", "")) or NoneHeld("certificate").words,
            ("certificate_resource",),
        ),
    ]
    if settings and settings[1]:
        rows.append(ReadoutRow(settings[0], "", settings[1], settings[2]))
    if spec.get("verify_domains"):
        rows.append(ReadoutRow("Verified at", "", ", ".join(spec["verify_domains"]), ("verify_domains",)))
    return tuple(rows)


NETWORK = ProviderSpec(
    NETWORK_KIND,
    "An address range.",
    NetworkSpec,
    actions={
        "reconcile": SAVED_ONLY,
    },
    label="Network",
    declaration_only=True,
    hostnames=None,
    readout=_network_readout,
    # No ``_from_record``: nothing sweeps a range. What HQ observes are the
    # things that answer inside one.
    key_hint=_network_key_hint,
)

AUTHORITY = ProviderSpec(
    AUTHORITY_KIND,
    "A certificate authority you trust.",
    CertificateAuthoritySpec,
    actions={
        "reconcile": SAVED_ONLY,
    },
    label="Certificate authority",
    declaration_only=True,
    hostnames=None,
    readout=_authority_readout,
    key_hint=_authority_key_hint,
)

MACHINE = ProviderSpec(
    MACHINE_KIND,
    "A machine no connection reports, added by hand with its addresses.",
    MachineSpec,
    actions={
        "reconcile": SAVED_ONLY,
    },
    label="Machine",
    stands_for=lambda _key, spec: ("machine", str(spec.get("name", ""))),
    home=lambda resource: named_page("control_plane:machine", resource, "name"),
    declaration_only=True,
    hostnames=None,
    readout=_machine_readout,
    # No ``_from_record``: nothing sweeps machines into an inventory, so
    # there is no record to adopt one from. What HQ observes about a machine
    # arrives as containers and connections, which name it in passing.
    key_hint=_machine_key_hint,
    # Half the addresses on a machine are the only record of it (nothing
    # reports the printer on the LAN) and half repeat what the tailnet
    # says. The field has to stay writable for the first kind, and it is
    # also the key that ties HQ's name for a machine to the tailnet's
    # different one, so this marks which is which rather than locking it.
    notes="hq.platform.application.provider_choices:machine_address_notes",
    removal_note=lambda _spec: "Anything forwarding to its addresses shows an unknown host.",
)

DELIVERY_TARGET = ProviderSpec(
    DELIVERY_TARGET_KIND,
    "A place certificates are installed.",
    TLSDeliveryTargetSpec,
    actions={
        "reconcile": locked("Its certificates use it when next applied."),
    },
    label="Certificate target",
    # A record of where its certificate is installed, so the certificate's.
    stands_for=lambda _key, spec: ("certificate", str(spec.get("certificate_resource", ""))),
    connection_providers=("ssh", "onepassword"),
    # Nothing to reconcile: this states how a target takes a certificate,
    # and the certificates that install there are what act on it.
    declaration_only=True,
    resolution_input=True,
    hostnames=None,
    name=_delivery_target_name,
    readout=_delivery_target_readout,
    # No ``_from_record`` for the same reason as a machine: how a place takes
    # a certificate is not something any provider reports, which is exactly
    # why it has to be stated.
    key_hint=_delivery_target_key_hint,
    choices="hq.platform.application.provider_choices:delivery_target",
    removal_note=lambda _spec: "Certificates stop being installed on it.",
)

# Declarations only: the controller half is still the core's.
DEFINITIONS = (NETWORK, AUTHORITY, MACHINE, DELIVERY_TARGET)

# The transports HQ's own declarations deliver through: a delivery target is
# reached over SSH or published into a password manager.
CONNECTIONS = {
    # A service account token is issued per vault and per permission, so the
    # one HQ carries can be write access to a single item's vault and nothing
    # else. That is the property the publishing adapter is built to deserve
    # rather than to rely on.
    "onepassword": ConnectionKind(
        "1Password",
        "scoped",
        SERVICE_ACCOUNT,
        create=(
            "A 1Password service account that can write only to the vault certificates are published to. "
            "HQ never reads its own credentials with it."
        ),
        create_url="https://developer.1password.com/docs/service-accounts/get-started/",
        gives="Renewed certificates published to a vault, for machines that fetch their own.",
    ),
    "ssh": ConnectionKind(
        "SSH",
        "coarse",
        SSH_TRANSPORT,
        create=(
            "An SSH key made for HQ alone, its public half in the machine's authorized_keys. "
            "A server HQ gives certificates or sites takes it as its forced-command line, never as a plain key."
        ),
        create_url="https://man.openbsd.org/ssh-keygen",
        gives="Proxy hosts and certificates on your machines, and which of their ports answer.",
        logs_in=True,
    ),
}

WORKS_WITH = {
    "onepassword": WorksWith(
        reads={
            "credentials kept there": (),
        },
        changes={
            "certificates": ("tls.delivery_target",),
        },
    ),
    "ssh": WorksWith(
        reads={
            "Caddy sites": ("caddy.route", "caddy.server"),
            "open ports": ("host.perimeter",),
            "logins": ("automation.login",),
            "restarts due": ("host.edge_reboot",),
        },
        changes={
            "Caddy sites": ("caddy.route",),
            "certificates": ("tls.certificate", "tls.delivery_target"),
        },
    ),
}
