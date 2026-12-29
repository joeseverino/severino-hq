"""Readings from the Cloudflare account credential.

Each record names only what HQ keeps. Build configuration, environment values,
SaaS and SCIM settings, client IDs and secrets are never named, so the schema
drops them. A part a reading could not read is declared in its ``parts`` and
stored as a part refusal, never in a record.
"""

from datetime import datetime

from pydantic import Field

from hq.platform.application.labels import field_label
from hq.platform.application.private_fields import IDENTIFIER, NAME, SENTENCE, private
from hq.platform.application.tone import Phrase, Tone

from ..certificate_authorities import authority_name
from ..consoles import cloudflare_dashboard, cloudflare_zero_trust
from ..dns_record_types import DNS_RECORD_TYPES_BY_ID
from ..names import access_covers, normalized_hostname
from ..permissions import Cloudflare
from .contract import Instant, ObservationRecord, ObservationSpec, ReadingPart, Stamp
from .join_keys import Address, Hostname, Upstream

CONTACT_SUBMISSION_KIND = "cloudflare.contact_submission"
WORKER_KIND = "cloudflare.worker"
ACCESS_APP_KIND = "cloudflare.access_app"
ACCESS_SERVICE_TOKEN_KIND = "cloudflare.access_service_token"  # noqa: S105 - a reading's kind, never a token
TUNNEL_KIND = "cloudflare.tunnel"
EDGE_CERTIFICATE_KIND = "cloudflare.edge_certificate"
ALERT_KIND = "cloudflare.alert"
# The credential's own token, read through it (``TokenRecord``).
API_TOKEN_KIND = "cloudflare.api_token"  # noqa: S105 - a reading's kind, never a token


class DomainRegistration(ObservationRecord):
    """What the registrar holds of a domain on the account."""

    expires_at: Instant = ""
    auto_renew: bool = False
    locked: bool = False
    status: str = ""
    registrar: str = ""


class ZoneRecord(ObservationRecord):
    """One domain the credential can see."""

    zone: Hostname
    connection_ref: str = ""
    account_id: str = ""
    status: str = ""
    plan: str = ""
    # How it answers over TLS, by Cloudflare's id of each setting read.
    posture: dict[str, str] = {}
    # None for a domain registered elsewhere, or one the registrar was not read for.
    registration: DomainRegistration | None = None


class DnsRecordRecord(ObservationRecord):
    """One DNS record as Cloudflare holds it."""

    connection_ref: str = ""
    zone: str
    record_id: str = ""
    name: str
    record_type: str
    content: str = ""
    # None on a type that has none.
    priority: int | None = None
    proxied: bool = False
    ttl: int = 1

    @property
    def _serves(self) -> bool:
        kind = DNS_RECORD_TYPES_BY_ID.get(self.record_type)
        return kind is not None and kind.declares_service

    @property
    def names(self) -> Hostname:
        """The name something answers at. A TXT, MX or CAA record carries policy, never a service."""

        return self.name if self._serves else ""

    @property
    def leads_to(self) -> Upstream:
        """Where it sends the name: the address, or the name it is an alias for."""

        return self.content if self._serves else ""


class D1DatabaseRecord(ObservationRecord):
    connection_ref: str = ""
    account_id: str = ""
    name: str
    uuid: str
    created_at: Stamp = None
    version: str = ""
    file_size: int | None = None


class ContactSubmissionRecord(ObservationRecord):
    """One message from a site's contact form, a row of its D1 table.

    The database is named on each row because the reader reads every database
    that holds the table, and HQ picks the inbox among them.
    """

    connection_ref: str = ""
    account_id: str = ""
    database_id: str = ""
    database: str = ""
    id: int
    created_at: Stamp = None
    updated_at: Stamp = None
    name: str = private(Field(default=""), NAME)
    email: str = private(Field(default=""), IDENTIFIER)
    message: str = private(Field(default=""), SENTENCE)
    status: str = ""
    assigned_to: str = private(Field(default=""), NAME)
    admin_notes: str = private(Field(default=""), SENTENCE)
    country: str = ""
    ip_address: str = private(Field(default=""), IDENTIFIER)
    browser: str = ""
    device: str = ""
    user_agent: str = ""
    source_url: str = ""
    turnstile: str = ""


class WorkerVersionRecord(ObservationRecord):
    id: str
    number: int | None = None
    # The share of the Worker's requests it serves, in percent.
    percentage: float = 100
    # What the deploy tagged it with (`wrangler deploy --tag`).
    tag: str = ""


# The Analytics Engine dataset HQ's events Worker writes one data point to for
# each request it answers: the route's path its first blob and only index,
# the status its first double.
ANSWERS_DATASET = "hq_events"


class WorkerAnswersRecord(ObservationRecord):
    """How many requests to one route the Worker answered with one status."""

    route: str
    status: int
    # Over the last day, and the last hour of it.
    requests: int
    last_hour: int


class WorkerDeploymentRecord(ObservationRecord):
    """One deployment of a Worker (List Deployments,
    https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/deployments/methods/list/)."""

    id: str
    created_on: Stamp = None
    # What made it: wrangler, api, dash, terraform, workersci.
    source: str = ""
    # The account member who made it.
    author_email: str = ""
    versions: tuple[WorkerVersionRecord, ...] = ()


class WorkerBindingRecord(ObservationRecord):
    """One binding of a version the Worker serves, by its type and the name the
    code reads it by; what it points at and any value it carries are never kept."""

    type: str
    name: str


class WorkerRecord(ObservationRecord):
    """One Worker script as Cloudflare runs it: its latest deployments, newest
    first and the first serving; the addresses it answers at; the bindings and
    observability of what it serves; what Workers analytics counted of it this
    month (UTC); and, for a version that binds HQ's answers dataset, its last
    day of answers by route and status.

    Its addresses are its hostnames, so a Worker shows on the service page of
    each one, as what runs it. A Worker with no address shows only on the
    Cloudflare connection's page.
    """

    WITHIN = "name"

    connection_ref: str = ""
    account_id: str = ""
    name: str
    deployments: tuple[WorkerDeploymentRecord, ...] = ()
    # Its custom domains (List Domains,
    # https://developers.cloudflare.com/api/resources/workers/subresources/domains/methods/list/).
    domains: tuple[str, ...] = ()
    # Whether it answers at its workers.dev address, and whether its versions
    # answer at Preview URLs, each a name under the account's workers.dev
    # subdomain, read where either is on, else "" (Get Worker subdomain and
    # the account's subdomain,
    # https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/subdomain/methods/get/).
    on_workers_dev: bool = False
    previews: bool = False
    subdomain: str = ""
    bindings: tuple[WorkerBindingRecord, ...] = ()
    # Whether Workers Logs and Traces are on (Get Script Settings,
    # https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/settings/methods/get/).
    logs: bool = False
    traces: bool = False
    requests: int | None = None
    errors: int | None = None
    # CPU time over the month, and per invocation, in microseconds.
    cpu_time_us: int | None = None
    cpu_time_p50_us: float | None = None
    cpu_time_p99_us: float | None = None
    answers: tuple[WorkerAnswersRecord, ...] | None = None

    @property
    def workers_dev(self) -> str:
        """Its workers.dev address while it answers there, else ""."""

        return workers_dev_address(self.name, self.subdomain, on=self.on_workers_dev)

    @property
    def answers_at(self) -> tuple[Hostname, ...]:
        """The names it answers at: its custom domains, then workers.dev."""

        return (*self.domains, self.workers_dev)


def workers_dev_address(name: str, subdomain: str, *, on: bool) -> str:
    """Where Cloudflare serves the Worker ``name`` under the account's
    workers.dev ``subdomain`` while it answers there, else ""."""

    return f"{name}.{subdomain}.workers.dev" if on and subdomain else ""


def _deployed(record: WorkerRecord) -> datetime | None:
    """When its latest deployment was made, the first Cloudflare lists."""

    return record.deployments[0].created_on if record.deployments else None


class AlertRecord(ObservationRecord):
    """One notification Cloudflare sent for the account, as its alert history
    keeps it. Its body and the address it went to are never kept."""

    connection_ref: str = ""
    account_id: str = ""
    id: str
    alert_type: str = ""
    # The policy that sent it, and its description.
    name: str = ""
    policy_id: str = ""
    description: str = ""
    # email, pagerduty or webhook.
    mechanism_type: str = ""
    sent: Stamp = None


# Cloudflare's notifications on what HQ reads of the account, each alert type in words
# by its alert_type (the Alerting API's alert types,
# https://developers.cloudflare.com/api/resources/alerting/), and the readings
# hearing of it makes due. Worker Issues alerts as
# workers_observability_real_time_issue; the vendored spec's pin predates it.
ALERTED = {
    "universal_ssl_event_type": ("Universal certificate", (EDGE_CERTIFICATE_KIND,)),
    "dedicated_ssl_certificate_event_type": ("Advanced certificate", (EDGE_CERTIFICATE_KIND,)),
    "access_custom_certificate_expiration_type": (Phrase("Access mTLS certificate expiring", Tone.ATTENTION), ()),
    "expiring_service_token_alert": (
        Phrase("Access service token expiring", Tone.ATTENTION),
        (ACCESS_SERVICE_TOKEN_KIND,),
    ),
    "tunnel_health_event": ("Tunnel health", (TUNNEL_KIND,)),
    "tunnel_update_event": ("Tunnel created or deleted", (TUNNEL_KIND,)),
    "workers_observability_real_time_issue": (Phrase("Worker issue", Tone.ATTENTION), (WORKER_KIND,)),
}


def _alert_said(record: AlertRecord) -> str:
    """An alert's type in its declared words, else its name in words."""

    alert_type = record.alert_type
    return str(ALERTED[alert_type][0]) if alert_type in ALERTED else field_label(alert_type)


class TokenRecord(ObservationRecord):
    """The connection's own token, as Token Details answers for the id its
    verification gives: each permission its allow policies grant and no deny
    policy takes back, as the API names it with its level ("Zone Read
    (zone)"). Its value is never kept."""

    connection_ref: str
    id: str
    status: str = ""
    # None when Token Details was refused or named no policy, so only its
    # verification was read.
    granted: list[str] | None


class AccessPolicyRecord(ObservationRecord):
    id: str = ""
    name: str = ""


class AccessAppRecord(ObservationRecord):
    connection_ref: str = ""
    account_id: str = ""
    id: str
    name: str = ""
    type: str = ""
    domain: str = ""
    # Each hostname, with the path a public one is held to; a private CIDR is left out.
    destinations: tuple[str, ...] = ()
    session_duration: str = ""
    policies: tuple[AccessPolicyRecord, ...] = ()

    @property
    def guards(self) -> tuple[Hostname, ...]:
        """The names it stands in front of, its main domain first, less their paths."""

        return tuple(scope.partition("/")[0] for scope in (self.domain, *self.destinations))

    def paths_on(self, hostname: str) -> tuple[str, ...] | None:
        """The paths it covers on ``hostname``, () when it covers all of it, or
        None when neither its domain nor a destination names it.

        A gate scoped as ``host/wp-admin*`` protects that path, not the name: the
        rest of the site answers anyone. Only a bare host, ``host/`` or ``host/*``
        stands in front of everything. Its host names ``hostname`` as
        Cloudflare Access matches it, wildcards included.
        """

        scopes = (scope.partition("/") for scope in (self.domain, *self.destinations))
        paths = {path: f"/{path}" for host, _, path in scopes if host and access_covers(host, hostname)}
        if not paths:
            return None
        return () if {"", "*"} & paths.keys() else tuple(paths.values())


class AccessAppRef(ObservationRecord):
    id: str = ""
    name: str = ""


class AccessServiceTokenRecord(ObservationRecord):
    connection_ref: str = ""
    id: str
    name: str = ""
    expires_at: Stamp = None
    created_at: Stamp = None
    # Applications with a policy whose include rules admit this token.
    apps: tuple[AccessAppRef, ...] | None = None


class TunnelIngressRecord(ObservationRecord):
    hostname: Hostname
    service: str = ""


class TunnelConnectionRecord(ObservationRecord):
    version: str = ""
    colo: str = ""
    origin_ip: Address = ""


class TunnelRecord(ObservationRecord):
    connection_ref: str = ""
    account_id: str = ""
    id: str
    name: str = ""
    status: str = ""
    created_at: Stamp = None
    conns_active_at: Stamp = None
    # "cloudflare" when the ingress is managed remotely, "local" when it lives
    # in the connector's own file and the API does not hold it.
    config_source: str | None = None
    ingress: tuple[TunnelIngressRecord, ...] | None = None
    connections: tuple[TunnelConnectionRecord, ...] | None = None


class EdgeCertificateRecord(ObservationRecord):
    WITHIN = "zone"

    connection_ref: str = ""
    account_id: str = ""
    zone: str
    id: str = ""
    type: str = ""
    hosts: tuple[Hostname, ...] = ()
    status: str = ""
    certificate_authority: str = ""
    # The earliest expiry among the pack's certificates.
    expires_on: Stamp = None


class RedirectRecord(ObservationRecord):
    connection_ref: str = ""
    account_id: str = ""
    zone: str
    # "rule" for a zone redirect rule, "page_rule" for a forwarding page rule.
    source: str = ""
    id: str = ""
    # Rules alone have a description, and say whether they keep the query string.
    description: str | None = None
    # The hostnames the rule matches, read from its expression or target.
    hostnames: tuple[str, ...] = ()
    # The destination: a static URL, or the expression that builds one.
    target: str = ""
    # The host the destination names, when it names one.
    target_host: str = ""
    status_code: int | None = None
    preserve_query_string: bool | None = None
    enabled: bool = True

    @property
    def answers(self) -> tuple[Hostname, ...]:
        """The names it sends elsewhere while it is on."""

        return self.hostnames if self.enabled else ()


def redirect_target(target_host: str, *, on: bool) -> str:
    """The host a redirect sends its names to, or "" when its target names none."""

    return normalized_hostname(target_host) if on else ""


def _redirect_title(record: RedirectRecord) -> str:
    return str(record.target_host or record.target or "")


def _tunnel_service(record: TunnelRecord, hostname: str) -> str:
    return next(
        (entry.service for entry in record.ingress or () if normalized_hostname(entry.hostname) == hostname),
        "",
    )


OBSERVATIONS = (
    ObservationSpec(
        API_TOKEN_KIND,
        "cloudflare_api",
        "Cloudflare API token",
        TokenRecord,
        requires=(Cloudflare.API_TOKENS_READ,),
        title=lambda record: record.id,
        relation="Token of",
    ),
    ObservationSpec(
        "cloudflare.d1_database",
        "cloudflare_api",
        "D1 database",
        D1DatabaseRecord,
        requires=(Cloudflare.D1_READ,),
        parts=(ReadingPart("file_size", "Database size", (Cloudflare.D1_READ,)),),
        title=lambda record: record.name,
        relation="Backed by D1 database",
        console=lambda record: cloudflare_dashboard(record.account_id, "workers", "d1", "databases", record.uuid),
    ),
    ObservationSpec(
        WORKER_KIND,
        "cloudflare_api",
        "Worker",
        WorkerRecord,
        requires=(Cloudflare.WORKERS_SCRIPTS_READ,),
        parts=(
            ReadingPart("invocations", "Worker invocations", (Cloudflare.ACCOUNT_ANALYTICS_READ,)),
            # The Analytics Engine SQL API takes the same permission
            # (x-api-token-group of analytics-engine-sql-query-post).
            ReadingPart("answers", "Worker answers by route", (Cloudflare.ACCOUNT_ANALYTICS_READ,)),
        ),
        fronted_as="cloudflare.dns_record",
        title=lambda record: record.name,
        relation="Runs on Worker",
        facet="runtime",
        names_services=True,
        at=_deployed,
        console=lambda record: cloudflare_dashboard(
            record.account_id, "workers", "services", "view", record.name, "production"
        ),
    ),
    ObservationSpec(
        ALERT_KIND,
        "cloudflare_api",
        "Cloudflare alert",
        AlertRecord,
        requires=(Cloudflare.NOTIFICATIONS_READ,),
        title=lambda record: record.name,
        describe=_alert_said,
        relation="Alerted on",
        at=lambda record: record.sent,
    ),
    ObservationSpec(
        CONTACT_SUBMISSION_KIND,
        "cloudflare_api",
        "Contact message",
        ContactSubmissionRecord,
        requires=(Cloudflare.D1_READ,),
        title=lambda record: f"Message #{record.id}",
        relation="Received through the contact form",
        withheld=True,
    ),
    ObservationSpec(
        ACCESS_APP_KIND,
        "cloudflare_api",
        "Access application",
        AccessAppRecord,
        short_label="Cloudflare Access",
        requires=(Cloudflare.ACCESS_APPS_AND_POLICIES_READ,),
        title=lambda record: record.name,
        relation="Behind Access",
        names_services=True,
        paths_on=AccessAppRecord.paths_on,
        request_header="Cf-Access-Jwt-Assertion",
        console=lambda record: cloudflare_zero_trust(record.account_id, "access", "apps"),
    ),
    ObservationSpec(
        ACCESS_SERVICE_TOKEN_KIND,
        "cloudflare_api",
        "Access service token",
        AccessServiceTokenRecord,
        requires=(Cloudflare.ACCESS_SERVICE_TOKENS_READ,),
        parts=(ReadingPart("apps", "Applications admitting it", (Cloudflare.ACCESS_APPS_AND_POLICIES_READ,)),),
        title=lambda record: record.name,
        relation="Let in by service token",
        expires=lambda record: record.expires_at,
    ),
    ObservationSpec(
        TUNNEL_KIND,
        "cloudflare_api",
        "Tunnel",
        TunnelRecord,
        requires=(Cloudflare.TUNNEL_READ,),
        parts=(
            ReadingPart("configuration", "Tunnel ingress", (Cloudflare.TUNNEL_READ,)),
            ReadingPart("connections", "Tunnel connections", (Cloudflare.TUNNEL_READ,)),
        ),
        title=lambda record: record.name,
        relation="Published through tunnel",
        relations=frozendict({"addresses": "Runs connector for tunnel"}),
        facet="proxy",
        names_services=True,
        upstream=_tunnel_service,
        console=lambda record: cloudflare_zero_trust(record.account_id, "networks", "tunnels"),
    ),
    ObservationSpec(
        EDGE_CERTIFICATE_KIND,
        "cloudflare_api",
        "Edge certificate",
        EdgeCertificateRecord,
        requires=(Cloudflare.ZONE_READ, Cloudflare.SSL_AND_CERTIFICATES_READ),
        title=lambda record: record.zone,
        relation="Covered by edge certificate",
        facet="certificate",
        fronted_by="cloudflare.dns_record",
        console=lambda record: cloudflare_dashboard(record.account_id, record.zone, "ssl-tls", "edge-certificates"),
        short_label="Edge",
        expires=lambda record: record.expires_on,
        issuer=lambda record: authority_name(record.certificate_authority),
    ),
    ObservationSpec(
        "cloudflare.redirect",
        "cloudflare_api",
        "Redirect",
        RedirectRecord,
        requires=(Cloudflare.ZONE_READ,),
        parts=(
            ReadingPart("rules", "Redirect rules", (Cloudflare.SINGLE_REDIRECT_READ,)),
            ReadingPart("page_rules", "Page rules", (Cloudflare.PAGE_RULES_READ,)),
        ),
        title=_redirect_title,
        relation="Redirects to",
        names_services=True,
        redirects_to=lambda record: redirect_target(record.target_host, on=record.enabled),
        redirect_status=lambda record: record.status_code,
        console=lambda record: cloudflare_dashboard(record.account_id, record.zone, "rules", "redirect-rules"),
    ),
)
