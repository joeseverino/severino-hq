"""How names resolve and who can reach what: the tailnet, AdGuard on the LAN,
and the public zone at Cloudflare."""

import json
from datetime import timedelta
from typing import Any

from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.desired_state import write_desired
from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.observations.cloudflare import (
    ACCESS_APP_KIND,
    API_TOKEN_KIND,
    DnsRecordRecord,
    workers_dev_address,
)
from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.observations.tailscale import OAUTH_CLIENT_KIND
from hq.domains.control_plane.permissions import Cloudflare
from hq.domains.control_plane.provider_adapters.contracts import PERMISSION_REFUSAL
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import record_spec
from hq.domains.control_plane.reading_parts import clean_refused_parts
from hq.platform.application.report_testing import refused_part
from hq.platform.core import bindings
lazy from hq.platform.application.security import internal_principal
lazy from hq.platform.application.sweep import ADOPT
lazy from hq.platform.application.zones import adopt_discovered_records

from . import doors
from .docker import BY_TAG
from .names import (
    ADGUARD,
    CLOUDFLARE,
    DESKTOP_NAME,
    GITHUB_LOGIN,
    HQ,
    LAN,
    LAN_SUBNET,
    LAPTOP,
    LAPTOP_NAME,
    MACHINE,
    OWNER,
    PHONE,
    PHONE_NAME,
    PROXY_REF,
    PUBLIC,
    SERVICES,
    TABLET_NAME,
    TAILNET,
    TAILNET_V4,
    TAILNET_V6,
    TAILSCALE,
    TV_NAME,
    WORKSTATION_NAME,
    ZONE,
    hexed,
    iso,
    magic_dns,
    node_id,
    now,
    tailnet_v4,
    tailnet_v6,
)
from .sweep import amend, store

# The tailnet: the owner reaches the server on 443, and nothing else is granted.
POLICY: dict[str, Any] = {
    "groups": {"group:admins": [OWNER]},
    "tagOwners": {"tag:server": ["group:admins"]},
    "grants": [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["tcp:443"]}],
    "tests": [{"src": OWNER, "accept": ["tag:server:443"]}],
}
# The policy as HQ keeps it, in the seeds that declare it.
POLICY_KEY = "tailnet-policy"
SETTINGS = {
    "devicesApprovalOn": True,
    "usersApprovalOn": True,
    "devicesAutoUpdatesOn": True,
    "devicesKeyDurationDays": 180,
    "aclsExternallyManagedOn": True,
}
# The laptop's node key, signed in to months ago, runs out inside the window
# HQ warns in: the one tailnet finding the estate raises.
LAPTOP_KEY_LEFT = timedelta(days=30)
# A domain that sends and takes no mail, and says so: a null MX, an SPF that
# allows nobody, a DKIM key revoked for every selector and a DMARC policy that
# rejects the rest. Beside that, what a zone gathers over a few years: a
# website behind the proxy, a status page and docs hosted elsewhere, and the
# verifications services asked for. Only an A, AAAA or CNAME record names a
# service, so each of those has something behind it (a proxied site, a host
# elsewhere); the apex is dual stack, and two records of one type on a name are
# a contradiction HQ reports. The rest are policy.
# Key, name, type, content, priority, proxied.
PUBLIC_RECORDS = (
    ("apex", ZONE, "A", "203.0.113.24", None, True),
    ("apex-v6", ZONE, "AAAA", "2001:db8::24", None, True),
    ("www", f"www.{ZONE}", "CNAME", ZONE, None, True),
    ("status", f"status.{ZONE}", "CNAME", "homelab-status.statuspage.example.net", None, False),
    ("docs", f"docs.{ZONE}", "CNAME", "homelab-docs.pages.example.net", None, False),
    ("mx", ZONE, "MX", ".", 0, False),
    ("spf", ZONE, "TXT", "v=spf1 -all", None, False),
    ("dkim", f"*._domainkey.{ZONE}", "TXT", "v=DKIM1; p=", None, False),
    (
        "dmarc",
        f"_dmarc.{ZONE}",
        "TXT",
        "v=DMARC1; p=reject; sp=reject; adkim=s; aspf=s; rua=mailto:dmarc-reports@example.com",
        None,
        False,
    ),
    ("site-verification", ZONE, "TXT", "google-site-verification=Xq3vLm9aT0pR7wKc2YhN5bDf8GjE1sUo4iZ6", None, False),
    ("atproto", f"_atproto.{ZONE}", "TXT", "did=did:plc:q7q3vlm9at0pr7wkc2yhn5bdf", None, False),
    ("domain-verification", f"_mail-verification.{ZONE}", "TXT", "mail-verify=b4d1e8c27f09a3561d", None, False),
    (
        "pages-challenge",
        f"_github-pages-challenge-{GITHUB_LOGIN}.{ZONE}",
        "TXT",
        "6f1c0b9e2d4a8b7c3e5f0a1d9c8b7a",
        None,
        False,
    ),
    ("caa", ZONE, "CAA", '0 issue "letsencrypt.org"', None, False),
    ("caa-wild", ZONE, "CAA", '0 issuewild "letsencrypt.org"', None, False),
    ("caa-pki", ZONE, "CAA", '0 issue "ca.example.net; validationmethods=dns-01"', None, False),
    ("caa-iodef", ZONE, "CAA", '0 iodef "mailto:security@example.com"', None, False),
    (
        "security",
        f"_security.{ZONE}",
        "TXT",
        "security_policy=https://example.com/.well-known/security.txt",
        None,
        False,
    ),
)
# A rewrite made in AdGuard's own screen for the printer, which no declaration
# claims: the one name HQ offers to take under its management.
HAND_MADE = {"domain": "printer.example.com", "answer": "10.100.200.47", "connection_ref": ADGUARD}
RENEWS_IN = timedelta(days=200)
# The zone's declaration, keyed by its name the way a key is written.
ZONE_KEY = ZONE.replace(".", "-")


def declare_rewrites():
    """Each name resolves on the LAN and the tailnet through AdGuard."""

    for hostname, container, _port, _image in SERVICES:
        # Declared as the rewrite AdGuard holds, which names the connection it was read through.
        spec = record_spec("adguard.rewrite", RewriteRecord(**_rewrite(hostname)))
        ManagedResource.objects.create(key=f"{container}-dns", kind="adguard.rewrite", spec=spec)


def _rewrite(hostname):
    return {"domain": hostname, "answer": TAILNET if hostname == HQ else LAN, "connection_ref": ADGUARD}


def declare_zone():
    ManagedResource.objects.create(key=ZONE_KEY, kind="cloudflare.zone", spec={"zone": ZONE})
    for key, *fields in PUBLIC_RECORDS:
        spec = record_spec("cloudflare.dns_record", DnsRecordRecord(**_record(*fields)))
        ManagedResource.objects.create(key=f"{ZONE_KEY}-{key}", kind="cloudflare.dns_record", spec=spec)


def _record(name, kind, content, priority, proxied):
    return {
        "zone": ZONE,
        "name": name,
        "record_type": kind,
        "content": content,
        # Cloudflare sets a proxied record's TTL itself, and says 1 for it.
        "ttl": 1 if proxied else 3600,
        "proxied": proxied,
        "priority": priority,
    }


def zone():
    """What Cloudflare and the public registry report about the domain."""

    expires = (now() + RENEWS_IN).isoformat()
    store("cloudflare.dns_record", *(_record(*fields) for _key, *fields in PUBLIC_RECORDS))
    store(
        "cloudflare.zone",
        {
            "zone": ZONE,
            "connection_ref": CLOUDFLARE,
            "posture": {"ssl": "strict", "min_tls_version": "1.2", "always_use_https": "on"},
            "registration": {"registrar": "Cloudflare, Inc.", "expires_at": expires, "auto_renew": True},
        },
    )
    store(
        "registry.domain",
        {
            "domain": ZONE,
            "registrar": "Cloudflare, Inc.",
            "registered_at": "2019-04-02T00:00:00Z",
            "expires_at": expires,
            "status": ["client transfer prohibited"],
            "read_at": iso(timedelta(hours=3)),
        },
    )
    store(
        "cloudflare.edge_certificate",
        {
            "connection_ref": CLOUDFLARE,
            "zone": ZONE,
            "id": hexed("edge-certificate", ZONE, length=32),
            "type": "universal",
            "hosts": [ZONE, f"*.{ZONE}"],
            "status": "active",
            "certificate_authority": "google",
            "expires_on": (now() + timedelta(days=71)).isoformat(),
        },
        # An advanced certificate for a name the universal one does not
        # serve, which its issuer did not renew inside its window and which
        # ran out three days ago, so the estate says it expired unrenewed.
        {
            "connection_ref": CLOUDFLARE,
            "zone": ZONE,
            "id": hexed("edge-certificate", f"shop.{ZONE}", length=32),
            "type": "advanced",
            "hosts": [f"shop.{ZONE}"],
            "status": "active",
            "certificate_authority": "lets_encrypt",
            "expires_on": (now() - timedelta(days=3)).isoformat(),
        },
    )
    # The events Worker, deployed before HQ's routes last changed, answering
    # on workers.dev alone.
    store(
        "cloudflare.worker",
        {
            "connection_ref": CLOUDFLARE,
            "account_id": "0123abcd",
            "name": "hq-events",
            "deployments": [
                {
                    "id": "example-deployment",
                    "created_on": iso(timedelta(days=6)),
                    "source": "wrangler",
                    "author_email": "operator@example.com",
                    "versions": [{"id": "example-version", "number": 14, "percentage": 100, "tag": ""}],
                },
                {
                    "id": "example-deployment-before",
                    "created_on": iso(timedelta(days=20)),
                    "source": "workersci",
                    "versions": [{"id": "example-version-before", "number": 13, "percentage": 100, "tag": ""}],
                },
            ],
            "on_workers_dev": True,
            "subdomain": "example",
            "bindings": [
                {"type": "durable_object_namespace", "name": "HUB"},
                {"type": "analytics_engine", "name": "ANSWERS"},
                {"type": "secret_text", "name": "GITHUB_WEBHOOK_SECRET"},
            ],
            "logs": True,
            "requests": 41_284,
            "errors": 3,
            "cpu_time_us": 33_521_000,
            "cpu_time_p50_us": 812.0,
            "cpu_time_p99_us": 4_210.0,
            # Tailscale signs with a secret the Worker no longer holds, so
            # every one of its deliveries is refused.
            "answers": [
                {"route": "/github", "status": 202, "requests": 1_240, "last_hour": 41},
                {"route": "/github", "status": 401, "requests": 3, "last_hour": 0},
                {"route": "/github", "status": 413, "requests": 1, "last_hour": 0},
                {"route": "/tailscale", "status": 401, "requests": 34, "last_hour": 12},
                {"route": "/cloudflare", "status": 202, "requests": 2, "last_hour": 1},
                {"route": "/socket", "status": 101, "requests": 6, "last_hour": 0},
            ],
        },
        # The zone's site, on its custom domain and still on workers.dev.
        {
            "connection_ref": CLOUDFLARE,
            "account_id": "0123abcd",
            "name": "site",
            "deployments": [
                {
                    "id": "example-site-deployment",
                    "created_on": iso(timedelta(days=2)),
                    "source": "wrangler",
                    "author_email": "operator@example.com",
                    "versions": [
                        {"id": "example-site-version", "number": 32, "percentage": 100, "tag": "6b9ef537d7a0"}
                    ],
                },
            ],
            "domains": [f"site.{ZONE}"],
            "on_workers_dev": True,
            "previews": True,
            "subdomain": "example",
            "bindings": [{"type": "assets", "name": "ASSETS"}, {"type": "d1", "name": "DB"}],
            "logs": True,
            "traces": True,
            "requests": 9_310,
            "errors": 0,
            "cpu_time_us": 50_270_000,
            "cpu_time_p50_us": 5_430.0,
            "cpu_time_p99_us": 10_149.0,
        },
        # The zone's blog, on its custom domain alone: its Preview URLs
        # stand behind Access.
        {
            "connection_ref": CLOUDFLARE,
            "account_id": "0123abcd",
            "name": "blog",
            "deployments": [
                {
                    "id": "example-blog-deployment",
                    "created_on": iso(timedelta(days=9)),
                    "source": "wrangler",
                    "author_email": "operator@example.com",
                    "versions": [{"id": "example-blog-version", "number": 7, "percentage": 100, "tag": ""}],
                },
            ],
            "domains": [f"blog.{ZONE}"],
            "previews": True,
            "subdomain": "example",
            "bindings": [{"type": "assets", "name": "ASSETS"}],
            "requests": 2_118,
            "errors": 0,
            "cpu_time_us": 6_904_000,
            "cpu_time_p50_us": 2_870.0,
            "cpu_time_p99_us": 6_312.0,
        },
    )
    # The sign-in in front of every Preview URL of the blog and the site: the
    # site still answers at its workers.dev address.
    store(
        ACCESS_APP_KIND,
        *(
            {
                "connection_ref": CLOUDFLARE,
                "account_id": "0123abcd",
                "id": hexed("access-app", worker, length=32),
                "name": f"{worker} previews",
                "type": "self_hosted",
                "domain": workers_dev_address(f"*-{worker}", "example", on=True),
                "destinations": [workers_dev_address(f"*-{worker}", "example", on=True)],
                "session_duration": "24h",
                "policies": [{"id": hexed("access-policy", worker, length=32), "name": "Service tokens"}],
            }
            for worker in ("blog", "site")
        ),
    )
    # The edge certificate's renewal, as the alert history keeps it.
    store(
        "cloudflare.alert",
        {
            "connection_ref": CLOUDFLARE,
            "account_id": "0123abcd",
            "id": "00000000-0000-4000-8000-0000000000a1",
            "alert_type": "universal_ssl_event_type",
            "name": "Certificate alerts",
            "policy_id": "00000000-0000-4000-8000-0000000000a2",
            "description": "Universal certificate issuance and renewal.",
            "mechanism_type": "webhook",
            "sent": iso(timedelta(minutes=9)),
        },
    )
    # The Cloudflare credential's own token, granted exactly what HQ asks of it.
    store(
        API_TOKEN_KIND,
        {
            "connection_ref": CLOUDFLARE,
            "id": hexed("token", CLOUDFLARE, length=32),
            "status": "active",
            "granted": [permission.api for permission in credential_permissions("cloudflare_api")],
        },
    )
    # The rest of the account: nothing on D1, service tokens or tunnels.
    for kind in (
        "cloudflare.d1_database",
        "cloudflare.access_service_token",
        "cloudflare.tunnel",
        "cloudflare.redirect",
    ):
        store(kind)


# What a zone left to itself drifts into, one of each thing HQ finds wrong
# about a domain (``findings.zone``): challenges an issuance left behind, a CAA
# record that refuses the authority renewing its certificate, an SPF past its
# lookup limit, a DMARC policy that delivers forgeries, a weaker TLS posture
# than its neighbor's, and a registration that will not renew.
NEGLECTED = (
    ("challenge", f"_acme-challenge.{ZONE}", "TXT", "example-challenge-token-one", None, False),
    ("challenge-www", f"_acme-challenge.www.{ZONE}", "TXT", "example-challenge-token-two", None, False),
    ("caa", ZONE, "CAA", '0 issue "ca.example.net"', None, False),
    (
        "spf",
        ZONE,
        "TXT",
        "v=spf1 " + " ".join(f"include:_spf{number}.example.net" for number in range(11)) + " -all",
        None,
        False,
    ),
    ("dmarc", f"_dmarc.{ZONE}", "TXT", "v=DMARC1; p=none; rua=mailto:dmarc-reports@example.com", None, False),
    # A name left pointing at a documentation address, where nothing answers: parked.
    ("parked", f"old.{ZONE}", "A", "192.0.2.80", None, False),
)
NEIGHBOR = "example.net"


def neglected():
    """The domain as ``NEGLECTED`` leaves it, beside a neighbor held to a
    stronger posture; returns the records it declared, for a sweep to read."""

    # Each record of the zone, one of the same key as it was left instead,
    # declared as it was left, so HQ's record and the zone agree.
    dropped = {"caa-wild", "caa-pki"}
    ManagedResource.objects.filter(key__in=[f"{ZONE_KEY}-{key}" for key in dropped]).delete()
    for key, *fields in NEGLECTED:
        spec = record_spec("cloudflare.dns_record", DnsRecordRecord(**_record(*fields)))
        ManagedResource.objects.update_or_create(
            key=f"{ZONE_KEY}-{key}", defaults={"kind": "cloudflare.dns_record", "spec": spec}
        )
    kept = {key: fields for key, *fields in (*PUBLIC_RECORDS, *NEGLECTED) if key not in dropped}
    store("cloudflare.dns_record", *(_record(*fields) for fields in kept.values()))
    store(
        "cloudflare.zone",
        {
            "zone": ZONE,
            "connection_ref": CLOUDFLARE,
            "posture": {"ssl": "full", "min_tls_version": "1.0"},
            "registration": {
                "registrar": "Cloudflare, Inc.",
                "expires_at": (now() + timedelta(days=40)).isoformat(),
                "auto_renew": False,
            },
        },
        {"zone": NEIGHBOR, "connection_ref": CLOUDFLARE, "posture": {"ssl": "strict", "min_tls_version": "1.2"}},
    )
    return ManagedResource.objects.filter(key__in=[f"{ZONE_KEY}-{key}" for key, *_ in NEGLECTED])


# The neglected domain's DMARC policy as its mail page saves it rejecting
# failing mail, every other tag kept.
DMARC_SAVED = "v=DMARC1; p=reject; rua=mailto:dmarc-reports@example.com"


def mail_saved():
    """The neglected domain's DMARC policy saved, and the sweep that read the
    record before the change applied: the declaration says the new policy, the
    sweep the old, under the one id Cloudflare gives the record, which the
    declaration was observed holding. Then the sweep's adoption, as the
    controller's report runs it."""

    key, name = f"{ZONE_KEY}-dmarc", f"_dmarc.{ZONE}"
    record_id = hexed("dns-record", key, length=32)
    amend("cloudflare.dns_record", change={"record_id": record_id}, name=name)
    declared = ManagedResource.objects.get(key=key)
    declared.status = {**declared.status, "record_id": record_id}
    write_desired(declared, {**declared.spec, "content": f'"{DMARC_SAVED}"'})
    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"), bindings.audit_operation(operation=ADOPT, principal=hq):
        adopt_discovered_records(principal=hq)


def mail_unset():
    """The domain with no SPF and no DMARC record, declared or live."""

    ManagedResource.objects.filter(key__in=[f"{ZONE_KEY}-spf", f"{ZONE_KEY}-dmarc"]).delete()
    for found in ({"name": ZONE, "content": "v=spf1 -all"}, {"name": f"_dmarc.{ZONE}"}):
        amend("cloudflare.dns_record", change=lambda _record: None, **found)


# A second SPF and a second DMARC record published at Cloudflare beside the
# domain's own, so receivers apply neither policy (RFC 7208 §4.5, RFC 7489 §6.6.3).
# Name, type, content, priority, proxied.
MAIL_DOUBLED = (
    (ZONE, "TXT", "v=spf1 include:_spf.mail.example.net ~all", None, False),
    (f"_dmarc.{ZONE}", "TXT", "v=DMARC1; p=none", None, False),
)


def mail_doubled():
    """The domain publishing ``MAIL_DOUBLED`` beside the SPF and DMARC records it declares."""

    amend("cloudflare.dns_record", *(_record(*fields) for fields in MAIL_DOUBLED))


# A subdomain that sends mail through a service of its own: bounces return to
# the service's servers, and it publishes its own sender policy, key and DMARC
# policy, each different from the domain's, none of them the domain's.
SUBDOMAIN_MAIL = (
    ("notify-mx1", f"bounce.notify.{ZONE}", "MX", "mx1.mail.example.net", 10, False),
    ("notify-mx2", f"bounce.notify.{ZONE}", "MX", "mx2.mail.example.net", 20, False),
    ("notify-spf", f"bounce.notify.{ZONE}", "TXT", "v=spf1 include:_spf.mail.example.net ~all", None, False),
    (
        "notify-dkim",
        f"s1._domainkey.notify.{ZONE}",
        "TXT",
        "v=DKIM1; k=rsa; p=MIIBIjANBgkqhkiG9w0BAQEFAAOC",
        None,
        False,
    ),
    ("notify-dmarc", f"_dmarc.notify.{ZONE}", "TXT", "v=DMARC1; p=quarantine", None, False),
)


def subdomain_mail():
    """The domain with ``SUBDOMAIN_MAIL`` published beside its own mail, declared and live."""

    for key, *fields in SUBDOMAIN_MAIL:
        spec = record_spec("cloudflare.dns_record", DnsRecordRecord(**_record(*fields)))
        ManagedResource.objects.create(key=f"{ZONE_KEY}-{key}", kind="cloudflare.dns_record", spec=spec)
    amend("cloudflare.dns_record", *(_record(*fields) for _key, *fields in SUBDOMAIN_MAIL))


def adguard():
    """The rewrites as AdGuard holds them, its settings, clients and lookups."""

    store("adguard.rewrite", *(_rewrite(hostname) for hostname, *_rest in SERVICES), HAND_MADE)
    store(
        "adguard.dns",
        {
            "connection_ref": ADGUARD,
            "version": "v0.107.55",
            "running": True,
            "protection_enabled": True,
            "dns_addresses": [LAN, TAILNET],
            "upstreams": [{"host": "dns.quad9.net", "transport": "https", "domains": []}],
            "upstream_mode": "load_balance",
            "dnssec_enabled": True,
            "filtering_enabled": True,
            "filter_lists": 3,
            "filter_rules": 182_406,
            "rewrites_enabled": True,
            "querylog_enabled": True,
            "querylog_retention_hours": 2160.0,
            "anonymize_client_ip": False,
        },
    )
    clients = ((LAPTOP_NAME, LAPTOP, 3), (PHONE_NAME, PHONE, 1))
    store(
        "adguard.client",
        *(
            {
                "connection_ref": ADGUARD,
                "name": name,
                "source": "persistent",
                "ids": [address],
                "addresses": [address],
                "use_global_settings": True,
                "filtering_enabled": True,
            }
            for name, address, _weight in clients
        ),
    )
    store(
        "adguard.query_summary",
        *(
            {
                "connection_ref": ADGUARD,
                "domain": hostname,
                "queries": 40 * port % 700 + 120,
                "blocked": 0,
                "client_count": len(clients),
                "clients": [
                    {"address": address, "name": name, "queries": weight * (40 * port % 700 + 120) // 4}
                    for name, address, weight in clients
                ],
                "last_seen": iso(timedelta(minutes=2)),
                "window_hours": 24.0,
            }
            for hostname, _container, port, _image in SERVICES
        ),
    )


# What the machine's owner named its tailnet device, and what the LAN calls
# it by: one spelling, a machine's name and a DNS name at once.
SHORT_NAME = "homebox"


def short_named():
    """The machine's tailnet device renamed to its short LAN name, which an
    AdGuard rewrite also answers and the LAN looks up: the machine's page
    shows the device and never that name's lookups or rewrite."""

    amend("tailscale.device", change={"name": SHORT_NAME, "dns_name": magic_dns(SHORT_NAME)}, name=MACHINE)
    amend("adguard.rewrite", {"domain": SHORT_NAME, "answer": LAN, "connection_ref": ADGUARD})
    looked_up = {"connection_ref": ADGUARD, "domain": SHORT_NAME, "queries": 42, "last_seen": iso(timedelta(minutes=2))}
    amend("adguard.query_summary", looked_up)


def token_short(*, unread: bool = False):
    """The Cloudflare token short of a permission, kept in an item with a
    bootstrap and far from expiry, so it is extended rather than minted anew:
    without DNS Write, or, ``unread``, without API Tokens Read, so its reading
    holds only its verification."""

    lacking = Cloudflare.DNS_WRITE.api
    change = (
        {"granted": None} if unread else (lambda token: {**token, "granted": sorted(set(token["granted"]) - {lacking})})
    )
    amend(API_TOKEN_KIND, change=change, connection_ref=CLOUDFLARE)
    store = {"vault": "Example Vault", "item": hexed("item", CLOUDFLARE, length=26), "bootstrap": BOOTSTRAP_ITEM}
    ProviderConnection.objects.filter(connection_ref=CLOUDFLARE).update(
        store=store, expires_at=now() + timedelta(days=90)
    )


# The 1Password item holding the token that may edit the others, as docs/Secrets.md names it.
BOOTSTRAP_ITEM = "op://Example Bootstrap/cloudflare"


# The proxy's admin port, which the grant opens beside 443 and the proxy binds
# only to loopback.
ADMIN_PORT = 81


def loopback_granted():
    """A grant and its test opening the proxy's admin port on its machine,
    which the sweep answers for and the proxy binds, and is read on, only at
    loopback: the machine's page and the policy page draw a granted port
    beside one that reaches nothing, and the finding about it raises,
    offering the amendment of the policy HQ keeps."""

    opened = f"{tailnet_v4(MACHINE)}:{ADMIN_PORT}"
    policy = {
        **POLICY,
        "grants": [
            *POLICY["grants"],
            {"src": ["group:admins"], "dst": [tailnet_v4(MACHINE)], "ip": [f"tcp:{ADMIN_PORT}"]},
        ],
        "tests": [{**test, "accept": [*test["accept"], opened]} for test in POLICY["tests"]],
    }

    granted = {"grants": policy["grants"], "tests": policy["tests"], "document": json.dumps(policy, indent=2)}
    rule = {"who": [OWNER], "to": [opened], "line": 2}
    reached = {"port": ADMIN_PORT, "who": [OWNER], "rules": [rule]}

    def bound(record):
        return {**record, "port_bindings": [{**item, "host_ip": "127.0.0.1"} for item in record["port_bindings"]]}

    amend("tailscale.policy", change=granted)
    ManagedResource.objects.create(
        key=POLICY_KEY, kind="tailscale.policy", spec={"document": json.dumps(policy, indent=2)}
    )
    amend("tailscale.device", change=lambda record: {**record, "reach": [*record["reach"], reached]}, name=MACHINE)
    amend(RUNTIME_KIND, change=bound, container=BY_TAG)
    # Its admin read the way a proxy bound to loopback is, from the machine itself.
    ProviderConnection.objects.filter(connection_ref=PROXY_REF).update(endpoint=f"http://127.0.0.1:{ADMIN_PORT}")


def lock_key(name):
    """A device's tailnet lock public key, as the controller writes one."""

    return f"tlpub:{hexed('lock', name)}"


def device(name, os, /, **extra):
    """A device as the controller writes one: its stable id, both addresses,
    the MagicDNS name without its trailing dot, the node key and the client's
    full version."""

    return {
        "name": name,
        "node_id": node_id(name),
        "addresses": [tailnet_v4(name), tailnet_v6(name)],
        "dns_name": magic_dns(name),
        "os": os,
        "online": True,
        "public_key": hexed("node", name),
        "lock_key": lock_key(name),
        "client_version": "1.76.6-t3b1a6e2c4-g5e7f9a1b3",
        # A Tailscale release out for every device, which the queue says once.
        "update_available": True,
        "authorized": True,
        "tags": [],
        "last_handshake": (now() - timedelta(minutes=1)).isoformat(),
        **extra,
    }


def clients_updating():
    """Beside the machine, its client set not to update itself, a Linux
    workstation whose client updates itself and a Windows desktop whose does
    not: the machine's update is a playbook's, the workstation's nobody's, and
    the desktop's its owner's."""

    amend("tailscale.device", change={"auto_update": False}, name=MACHINE)
    amend(
        "tailscale.device",
        device(WORKSTATION_NAME, "linux", user=OWNER, auto_update=True),
        device(DESKTOP_NAME, "windows", user=OWNER, auto_update=False),
    )


# What the local daemon says of a device, which stands when the API does not answer.
_DAEMON = ("name", "node_id", "addresses", "dns_name", "os", "online", "public_key", "last_seen", "last_handshake")


def tailnet_api_refused():
    """The devices as the local daemon alone gives them, the API having
    refused HQ's credential what only it says."""

    amend("tailscale.device", change=lambda record: {key: record[key] for key in (*_DAEMON, "tags") if key in record})
    refused = refused_part("settings", refusal=PERMISSION_REFUSAL, reason="the service answered 403")
    ProviderInventory.objects.filter(kind="tailscale.device").update(
        refused_parts=clean_refused_parts("tailscale.device", [refused])
    )


def tailnet():
    """The host, the laptop the demo is read from, and a phone that is away;
    the policy and lock, which the phone and the laptop sign for."""

    at = now()

    reach = [{"port": 443, "who": [OWNER], "rules": [{"who": [OWNER], "to": ["tag:server:443"], "line": 1}]}]
    # iOS gives an app no name but this one for its device, so the two share it.
    handheld = {"name": "localhost", "user": OWNER, "online": False}
    store(
        "tailscale.device",
        device(
            MACHINE,
            "linux",
            self=True,
            tags=["tag:server"],
            reach=reach,
            # Its LAN offered as a subnet route, and approved.
            advertised_routes=[LAN_SUBNET],
            enabled_routes=[LAN_SUBNET],
            endpoints=[f"{LAN}:41641", f"{PUBLIC}:41641", "[2001:db8:4f1a:2e00:5054:ff:fe12:3456]:41641"],
        ),
        # Offered an update on the release the edge runs with none offered,
        # so it is not said to need one.
        device(
            LAPTOP_NAME,
            "macOS",
            client_version="1.78.0-t4c2b7f3d5-g6f8a0b2c4",
            user=OWNER,
            active=True,
            direct_endpoint=f"{PUBLIC}:41641",
            rx_bytes=48_213_904,
            tx_bytes=6_120_448,
            key_expires=(at + LAPTOP_KEY_LEFT).isoformat(),
        ),
        # Off the tailnet since yesterday, so the machines list says it is away.
        device(PHONE_NAME, "iOS", **handheld, last_seen=(at - timedelta(days=1)).isoformat()),
        # A tablet off the tailnet for a week, and a TV on it, so the machines are a run of six.
        device(TABLET_NAME, "iOS", **handheld, last_seen=(at - timedelta(days=7)).isoformat()),
        device(TV_NAME, "tvOS", user=OWNER),
    )
    store(
        "tailscale.policy",
        {
            "record": "policy",
            "document": json.dumps(POLICY, indent=2),
            "groups": [{"name": "group:admins", "members": [OWNER]}],
            "tags": [{"name": "tag:server", "owners": ["group:admins"]}],
            "grants": POLICY["grants"],
            "tests": POLICY["tests"],
            "settings": SETTINGS,
            "dns": {"dns": [TAILNET], "magicDNS": True},
        },
    )
    store(
        "host.tailnet_lock",
        {
            "record": "lock",
            "enabled": True,
            "node_key_signed": True,
            "signers": [{"key": lock_key(name), "kind": "25519", "votes": 1} for name in (PHONE_NAME, LAPTOP_NAME)],
        },
    )
    store(
        "tailscale.settings",
        {
            "record": "settings",
            "devices_approval_on": True,
            "devices_key_duration_days": 180,
            "devices_auto_updates_on": True,
            "users_approval_on": True,
            "regional_routing_on": False,
            "posture_identity_collection_on": False,
            "https_enabled": True,
            "acls_externally_managed_on": True,
        },
    )
    store(
        "tailscale.dns",
        {"record": "dns", "nameservers": [TAILNET], "override_local_dns": True, "magic_dns": True, "search_paths": []},
    )
    store(
        "tailscale.user",
        {
            "id": "example-user",
            "display_name": "Example",
            "login_name": OWNER,
            "role": "owner",
            "status": "active",
            "created": "2024-01-08T10:00:00Z",
            "last_seen": iso(timedelta(minutes=1)),
        },
    )
    # The tailnet credential's own client, granted exactly what HQ asks of it.
    store(
        OAUTH_CLIENT_KIND,
        {
            "connection_ref": TAILSCALE,
            "id": "kExample1CNTRL",
            "key_type": "client",
            "scopes": [permission.api for permission in credential_permissions("tailscale")],
            "tags": ["tag:hq"],
        },
    )


# Only the tailnet reaches the proxy.
TAILNET_ONLY = {
    "satisfy_any": False,
    "pass_auth": False,
    "authorization_count": 0,
    "implicit_deny": True,
    "clients": [
        {"directive": "allow", "address": str(TAILNET_V4)},
        {"directive": "allow", "address": str(TAILNET_V6)},
    ],
}
