"""Nginx Proxy Manager: the proxy hosts HQ declares. The controller reads and writes them."""

import math
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from hq.platform.application.command_fields import Checked, NonEmpty, Reason, RequiredText
from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import LABELS
from hq.platform.application.ui import ended
from hq.platform.core.network import split_host_port

from ..certificate_authorities import npm_issuer
from ..connection_shapes import LOGIN
from ..names import HOST_PATTERN, HOSTNAME_LENGTH
from ..observations import npm as readings
from ..provider_spec import (
    WRITTEN_AS_IS,
    ConnectionKind,
    NameContext,
    ProviderModel,
    ProviderResolutionContext,
    ProviderSpec,
    ReadoutRow,
    applies,
)
from .contracts import IngressPolicy, ServedCertificate

# Nginx's directive for the largest request body, with the comment lines
# just above it, which say what it is for. The controller's npmBodyLimit reads
# the same directive.
_BODY_LIMIT = re.compile(
    r"(?:^[ \t]*#.*\n)*^[ \t]*client_max_body_size[ \t]+(\d+)([kmg]?)[ \t]*;[ \t]*(?:\n|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
# Bytes in each of nginx's units.
_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def body_limit(config: str) -> tuple[int, str] | None:
    """The body limit nginx's directive in ``config`` sets, in MiB rounded up
    (0, as nginx reads it, for any size), and the config without it; ``None``
    where it sets none."""

    found = _BODY_LIMIT.search(config)
    if found is None:
        return None
    size = math.ceil(int(found[1]) * _UNITS[found[2].lower()] / 1024**2)
    return size, (config[: found.start()] + config[found.end() :]).strip("\n")


def _no_body_limit(value: str) -> str:
    # The controller writes the spec's own field as this directive, and nginx
    # refuses a config that sets it twice.
    if body_limit(value) is not None:
        raise ValueError
    return value


# The corroborating headers NPM adds beside X-Forwarded-For: client, then scheme.
FORWARDING_HEADERS = ("X-Real-IP", "X-Forwarded-Scheme")


def ingress_policy(record: readings.ProxyHostRecord) -> IngressPolicy:
    """A proxy host record's access list, in provider-neutral terms."""

    policy, restricted = record.access_policy, bool(record.access_list_id)
    if policy is None:
        return IngressPolicy(record.domain_names, restricted)
    return IngressPolicy(
        hostnames=record.domain_names,
        restricted=restricted,
        rules=tuple((rule.directive.lower(), rule.address.lower()) for rule in policy.clients),
        implicit_deny=policy.implicit_deny,
        satisfy_any=policy.satisfy_any,
        passes_auth=policy.pass_auth,
        authorizations=policy.authorization_count,
    )


def served_certificate(record: readings.ProxyHostRecord) -> ServedCertificate | None:
    """The certificate a proxy host record serves its names with, when it names one."""

    held = record.certificate
    if held is None or not held.name:
        return None
    return ServedCertificate(record.domain_names, held.name, held.expires_on, issuer=npm_issuer(held.provider))


class NPMProxyHostSpec(ProviderModel):
    """A proxy host in Nginx Proxy Manager: the names it serves and the service behind them."""

    domain_names: Annotated[list[str], NonEmpty()] = Field(
        title="Hostnames",
        description="One per line.",
    )
    forward_scheme: Annotated[Literal["http", "https"], Describe(api="How the proxy connects to your service.")] = (
        Field(
            title="Reach it over",
        )
    )
    forward_host: RequiredText = Field(
        max_length=HOSTNAME_LENGTH,
        pattern=HOST_PATTERN,
        title="Send traffic to",
        description="The service's address, usually an internal IP.",
    )
    forward_port: Annotated[int, Describe(api="The port the service listens on at that address.")] = Field(
        ge=1, le=65535, title="Port"
    )
    certificate_resource: Annotated[
        str, Describe("Required when Force HTTPS is on.", api="The certificate for these names.")
    ] = Field(
        default="",
        title="Certificate",
    )
    force_ssl: bool = Field(
        default=True,
        title="Force HTTPS",
        description="Redirect HTTP to HTTPS.",
    )
    http2: Annotated[bool, Describe(api="Whether the proxy serves these names over HTTP/2.")] = Field(
        default=True, title="HTTP/2"
    )
    websocket: bool = Field(
        default=False,
        title="Allow websockets",
        description="Needed for live updates, terminals and chat.",
    )
    caching_enabled: Annotated[bool, Describe(api="Whether the proxy caches static assets.")] = Field(
        default=False, title="Cache assets"
    )
    block_exploits: bool = Field(
        default=True,
        title="Block common exploits",
        description="Nginx Proxy Manager's built-in request filtering.",
    )
    access_list_id: int = Field(
        default=0,
        ge=0,
        # The controller holds it as Go's int, 64 bits on every host it runs on.
        le=2**63 - 1,
        title="Access list",
        description="An Nginx Proxy Manager access list id. 0 means none.",
        json_schema_extra={LABELS: {"0": "none"}},
    )
    advanced_config: Annotated[
        str,
        WRITTEN_AS_IS,
        Describe(
            "Passed through as-is. Usually blank.",
            api="Only a signed-in person changes it. Leave it out to keep what is there.",
        ),
        Checked(
            _no_body_limit, Reason("body_limit_has_its_field", "must leave client_max_body_size to Largest request")
        ),
    ] = Field(
        default="",
        title="Extra nginx configuration",
        json_schema_extra={"contentMediaType": "text/x-nginx-conf"},
    )
    client_max_body_size: int | None = Field(
        default=None,
        ge=0,
        # The controller holds it as Go's int, as it does the access list id.
        le=2**63 - 1,
        title="Largest request",
        description="In MB, 0 for any size. Blank keeps Nginx Proxy Manager's own limit.",
        json_schema_extra={LABELS: {"0": "any size"}},
    )
    hsts_enabled: Annotated[bool, Describe(api="Whether the proxy sends Strict-Transport-Security.")] = Field(
        default=False, title="HSTS"
    )
    hsts_subdomains: Annotated[bool, Describe(api="Whether that header covers every subdomain.")] = Field(
        default=False, title="HSTS on subdomains"
    )
    trust_forwarded_proto: Annotated[
        bool, Describe(api="Whether the proxy trusts the X-Forwarded-Proto header sent to it.")
    ] = Field(default=False, title="Trust X-Forwarded-Proto")
    serving: Annotated[bool, Describe(api="Whether Nginx Proxy Manager has the host switched on.")] = True


class ResolvedNPMProxyHostSpec(NPMProxyHostSpec):
    certificate_id: int | None = Field(default=None, ge=1)


class NPMProxyHostStatus(ProviderModel):
    """A proxy host as its reconcile left it: its names, and where it forwards them."""

    domain_names: list[str]
    forward: str


class NPMProxyHostRemoval(ProviderModel):
    """The names Nginx Proxy Manager no longer serves."""

    domain_names: list[str]
    removed: bool


def _resolve(authored: dict[str, Any], context: ProviderResolutionContext) -> dict[str, Any]:
    resource_key = authored.get("certificate_resource")
    status = (
        context.resource_status(resource_key, ("tls.certificate", "tls.uploaded_certificate"))
        if resource_key and context.resource_status
        else None
    )
    return {
        **authored,
        "certificate_id": status.npm_certificate_id if status else None,
    }


def _forward(fields: dict[str, Any]) -> str:
    """Where a proxy host sends requests, from a spec or a record alike."""

    return f"{fields.get('forward_scheme', '')}://{fields.get('forward_host', '')}:{fields.get('forward_port', '')}"


def _from_record(record: readings.ProxyHostRecord) -> dict[str, Any]:
    return {
        "domain_names": list(record.domain_names),
        "forward_scheme": record.forward_scheme,
        "forward_host": record.forward_host,
        "forward_port": record.forward_port,
        "certificate_resource": "",
        "force_ssl": record.ssl_forced,
        "http2": record.http2_support,
        "websocket": record.allow_websocket_upgrade,
        "caching_enabled": record.caching_enabled,
        "block_exploits": record.block_exploits,
        "access_list_id": record.access_list_id,
        "advanced_config": record.advanced_config,
        "client_max_body_size": record.client_max_body_size,
        "hsts_enabled": record.hsts_enabled,
        "hsts_subdomains": record.hsts_subdomains,
        "trust_forwarded_proto": record.trust_forwarded_proto,
        "serving": record.enabled,
    }


def _seed(context: NameContext) -> dict[str, Any]:
    host, port = split_host_port(context.origin_address or context.origin)
    result: dict[str, Any] = {"domain_names": [context.hostname]}
    if host and port.isdigit():
        result.update(forward_host=host, forward_port=int(port))
    if len(context.certificates) == 1:
        result["certificate_resource"] = context.certificates[0]
    return result


DEFINITION = ProviderSpec(
    "npm.proxy_host",
    "Forwards a hostname to a service on your network over HTTPS. HQ creates it in Nginx Proxy Manager if it does not exist.",
    NPMProxyHostSpec,
    ResolvedNPMProxyHostSpec,
    _resolve,
    record=readings.ProxyHostRecord,
    actions={"reconcile": applies(automatic=True), "delete": applies()},
    reports={"reconcile": NPMProxyHostStatus, "delete": NPMProxyHostRemoval},
    label="Proxy host",
    connection_providers=("npm",),
    removal_note=lambda spec: ended("These names stop being served: " + ", ".join(spec.get("domain_names", ()))),
    choices="hq.platform.application.provider_choices:proxy_choices",
    required_on_create=("certificate_resource",),
    unobservable_fields=("certificate_resource",),
    advanced_fields=(
        "http2",
        "websocket",
        "caching_enabled",
        "block_exploits",
        "access_list_id",
        "advanced_config",
        "client_max_body_size",
        "hsts_enabled",
        "hsts_subdomains",
        "trust_forwarded_proto",
        "serving",
    ),
    facet="proxy",
    ingress_policy=ingress_policy,
    served_certificate=served_certificate,
    forwarding_headers=FORWARDING_HEADERS,
    body_limit="client_max_body_size",
    hostnames=lambda spec: tuple(spec["domain_names"]),
    certificate=lambda spec: str(spec.get("certificate_resource", "") or ""),
    origin=lambda spec: f"{spec['forward_host']}:{spec['forward_port']}",
    leads_by=("domain_names", "forward_scheme", "forward_host", "forward_port", "access_list_id", "serving"),
    seed=_seed,
    _from_record=_from_record,
    readout=lambda spec, status: (
        ReadoutRow(
            "Forwards to",
            _forward(spec),
            _forward(status) if status else "",
            ("forward_scheme", "forward_host", "forward_port"),
        ),
        ReadoutRow("TLS", "forced" if spec.get("force_ssl") else "optional", "", ("force_ssl",)),
    ),
)
DEFINITIONS = (DEFINITION,)
OBSERVATIONS = readings.OBSERVATIONS

# The connection this provider's credential arrives through, beside its kinds:
# admitting the module admits both.
CONNECTIONS = {
    "npm": ConnectionKind(
        "Nginx Proxy Manager",
        "coarse",
        LOGIN,
        create="A user in Nginx Proxy Manager, under Users, allowed to manage proxy hosts and certificates.",
        create_url="https://nginxproxymanager.com/guide/",
        gives="Your proxy hosts, their certificates, and whom each one lets in.",
    )
}
