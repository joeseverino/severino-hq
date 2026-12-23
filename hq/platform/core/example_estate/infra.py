"""The machine, every name it serves, the certificate in front of them, and
the connections HQ reads them through."""

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from django.db.models import Q
from django.utils import timezone
from django.utils.timezone import localtime

from hq.domains.control_plane.models import (
    DashboardConfiguration,
    DashboardMachine,
    DashboardRefreshRequest,
    InboundSource,
    ManagedResource,
    OperationRequest,
    ProviderConnection,
)
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.glance import MACHINE_KIND as MACHINE_TELEMETRY, WEATHER_KIND
from hq.domains.control_plane.observations.public_registry import IMAGE_KIND, UPSTREAM_KIND
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.domains.control_plane.observations.tailscale import EXIT_ROUTES
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import cadence, readings
from hq.platform.application.certificate_renewal import DUE as RENEWAL_DUE
from hq.platform.application.conditions import READY, Condition
from hq.platform.application.inbound_events import channel
from hq.platform.application.inventory import keep, keep_stated
from hq.platform.application.outbound_work import reader_of
from hq.platform.application.references import Kind
from hq.platform.application.report_testing import certificate_served, report_connections
from hq.platform.core.models import UpstreamReading
lazy from hq.platform.application.capabilities import run_capability
lazy from hq.platform.application.connections.credential_sight import sight_by_connection
lazy from hq.platform.application.controller import (
    ControllerReport,
    claim_next_operation,
    report_operation,
    schedule_automatic_operations,
)
lazy from hq.platform.application.findings.derived import estate_findings
lazy from hq.platform.application.resource_capabilities import REMOVAL_CAPABILITY
lazy from hq.platform.application.security import Principal, web_principal
lazy from hq.platform.application.sequence_steps import INSTANCE

from . import doors, network, work
from .names import (
    ADGUARD,
    BACKUPS,
    CLOUDFLARE,
    CONTAINERS,
    CONTROLLER,
    EDGE,
    GITHUB,
    HQ,
    LAN,
    LAPTOP,
    LAPTOP_NAME,
    MACHINE,
    PORTAINER,
    PROXY,
    PROXY_REF,
    PUBLIC,
    SERVICES,
    SOCKET_PROXY,
    SSH,
    TAILNET,
    TAILNET6,
    TAILSCALE,
    ZONE,
    container_id,
    digest,
    image_ref,
    iso,
    magic_dns,
    node_id,
    now,
    stamp,
    tailnet_v4,
    tailnet_v6,
)
from .sweep import amend, store

CERTIFICATE = "wildcard-example-com"
# Inside its renewal window, so renewing it is one of the things to do.
CERTIFICATE_EXPIRES = timedelta(days=24)
# Left in the proxy from before the wildcard, when the media server answered
# at this name: one certificate twice, as the proxy issued it and as it was
# uploaded by hand, lapsed on one day and serving nothing, so deleting them
# is one of the things to do.
LEFT_OVER = "media.example.com"
LEFT_OVER_LAPSED = timedelta(days=12)


def declare():
    ManagedResource.objects.create(
        key=MACHINE,
        kind="machine",
        spec={"name": MACHINE, "role": "Docker host", "addresses": [LAN, TAILNET, TAILNET6]},
    )
    network.declare_rewrites()
    for hostname, container, port, _image in SERVICES:
        ManagedResource.objects.create(key=f"{container}-proxy", kind="npm.proxy_host", spec=_route(hostname, port))
    for container, _port, _image in CONTAINERS:
        spec: dict[str, Any] = {"connection_ref": PORTAINER, "host": MACHINE, "name": container}
        if container == SOCKET_PROXY:
            spec["holds_docker_socket"] = True
        ManagedResource.objects.create(key=f"{container}-container", kind="portainer.container", spec=spec)
    ManagedResource.objects.create(
        key=CERTIFICATE,
        kind="tls.certificate",
        spec={
            "certificate_name": CERTIFICATE,
            "domains": [f"*.{ZONE}"],
            "install_on": [PROXY_REF, SSH, "onepassword"],
            "renewal_window_days": 30,
        },
    )
    # The machine's tailnet device, a second record of the one machine.
    ManagedResource.objects.create(
        key=f"{MACHINE}-device",
        kind="tailscale.device",
        spec={"connection_ref": TAILSCALE, "node_id": node_id(MACHINE), "name": MACHINE},
    )
    # One certificate installed in three places: the proxy, a Caddy on the
    # machine reached over SSH, and a vault item.
    for ref, place in (
        (PROXY_REF, {"kind": "npm", "verify_domains": [HQ]}),
        (SSH, {"kind": "caddy", "certificate_directory": "/etc/caddy/certificates"}),
        ("onepassword", {"kind": "onepassword", "vault": "Certificates", "item": CERTIFICATE}),
    ):
        ManagedResource.objects.create(
            key=f"{ref}-certificate-target",
            kind="tls.delivery_target",
            spec={"connection_ref": ref, "name": CERTIFICATE, "certificate_resource": CERTIFICATE, **place},
        )
    network.declare_zone()
    observe(ManagedResource.objects.all())


def _route(hostname, port):
    return {"domain_names": [hostname], "forward_scheme": "http", "forward_host": LAN, "forward_port": port}


def observe(declared):
    """One sweep read each of ``declared`` just now, and found it as declared.

    The certificate holds what its last apply reported, and the domain also
    carries the connection its read came through."""

    for record in declared:
        ManagedResource.objects.filter(pk=record.pk).update(
            last_observed_at=now(),
            observed_generation=1,
            status=_certificate_until(now() + CERTIFICATE_EXPIRES)
            if record.key == CERTIFICATE
            else record.spec | ({"connection_ref": CLOUDFLARE} if record.key == network.ZONE_KEY else {}),
            conditions=[{"type": READY, "status": True, "reason": "Reconciled", "message": ""}],
        )


def _certificate_until(expires: datetime) -> dict[str, Any]:
    """What an apply reports of a 90-day certificate served until ``expires``."""

    issued = expires - timedelta(days=90)
    return certificate_served(issuer="Let's Encrypt", not_after=expires.isoformat(), not_before=issued.isoformat())


def certificate_expires_in(days: int) -> None:
    """The certificate HQ issues, as its last issue reported it, ``days`` from expiring."""

    status = _certificate_until(now() + timedelta(days=days))
    ManagedResource.objects.filter(key=CERTIFICATE).update(status=status)


def connection_aged() -> None:
    """The Cloudflare API connection as an estate nobody read for weeks
    finds it: its last report two months old, each reading through it a day
    older still, and its token run out a week after that report."""

    reported = now() - timedelta(days=60)
    kinds = [seen.kind for seen in sight_by_connection()[0][CLOUDFLARE].sights]
    ProviderInventory.objects.filter(kind__in=kinds).update(observed_at=reported - timedelta(days=1))
    ProviderConnection.objects.filter(connection_ref=CLOUDFLARE).update(
        observed_at=reported, reported_at=reported, expires_at=reported + timedelta(days=7)
    )


def connections_unused() -> None:
    """The ACME account and the events socket before HQ used either: the
    certificate it issues not issued yet, and the event listener never heard."""

    ManagedResource.objects.filter(key=CERTIFICATE).update(status={})
    UpstreamReading.objects.filter(key=readings.heartbeat(channel(InboundSource.WORKER))).delete()


def certificate_renewal(ended: str) -> None:
    """The certificate HQ issues, 20 days from expiring, its renewal queued by
    the controller as its window opened and left as ``ended`` says: taken
    (``renewing``), taken and never reported until 5 days are left
    (``renewal-stuck``), or reported failed (``renewal-failed``) or ``renewed``."""

    certificate_expires_in(20)
    with doors.controller("schedule"):
        scheduled = schedule_automatic_operations(CONTROLLER)["scheduled"]
    if not scheduled:
        raise RuntimeError("The estate's certificate renewal was not queued.")
    with doors.controller("claim"):
        claimed = claim_next_operation(CONTROLLER, capabilities=(("tls.certificate", "renew"),))["operation"]
    if claimed is None:
        raise RuntimeError("The estate's certificate renewal was not claimed.")
    if ended == "renewal-stuck":
        certificate_expires_in(5)
    if ended in ("renewing", "renewal-stuck"):
        return
    record = ManagedResource.objects.get(key=CERTIFICATE)
    if ended == "renewed":
        status = _certificate_until(now() + timedelta(days=90))
        ready: list[Condition] = [{"type": READY, "status": True, "reason": "Renewed", "message": ""}]
        report = ControllerReport(success=True, observed_generation=record.generation, status=status, conditions=ready)
    else:
        said = "DNS-01 challenge for example.com failed: the TXT record was not found."
        report = ControllerReport(success=False, observed_generation=record.generation, message=said)
    with doors.controller("report"):
        report_operation(claimed["id"], report, controller_id=CONTROLLER)


def certificate_not_saved() -> None:
    """The certificate HQ issues, its last pass refused by the vault item it writes its
    facts to, the proxy's port unanswered then, and the connection it is installed through gone since."""

    target = "onepassword-certificate-target"
    said = f"1Password write for {target}: exit 1: [ERROR] invalid JSON provided"
    certificate = ManagedResource.objects.filter(key=CERTIFICATE)
    facts = [{"target": target, "written": False, "detail": said}]
    held = certificate.get()
    missed = {
        "consumer": PROXY_REF,
        "domain": HQ,
        "endpoint": LAN,
        "port": "443",
        "reason": "The connection timed out.",
    }
    certificate.update(
        spec={**held.spec, "install_on": ["backup-proxy"]},
        status={**held.status, "published_facts": facts, "unreachable_consumers": [missed]},
    )


def answering(ref, provider, endpoint, detail, reaches=()):
    # Each manages, as a set-up HQ's do, so every action is offered. Only a
    # controller applies one, and the estate has none.
    return {
        "connection_ref": ref,
        "provider": provider,
        "endpoint": endpoint,
        "manages": True,
        "reaches": list(reaches),
        "ok": True,
        "probed": True,
        "detail": detail,
    }


def connections(*more, token_left=timedelta(days=12)):
    """Each connection the controller reports, and ``more`` beside them; the
    Cloudflare API token has ``token_left``, inside its renewal window unless
    a caller says otherwise."""

    report_connections(
        [
            answering(
                PORTAINER, "portainer", "https://portainer.example.com", "1 of 1 environment reachable.", [MACHINE]
            ),
            {
                **answering(CLOUDFLARE, "cloudflare_api", "https://api.cloudflare.com/client/v4", "1 zone.", [ZONE]),
                "expires_at": (timezone.now() + token_left).isoformat(),
            },
            answering(PROXY_REF, "npm", f"http://{LAN}:81", f"{len(SERVICES)} proxy hosts."),
            answering(ADGUARD, "adguard", f"http://{LAN}:3080", f"{len(SERVICES) + 1} rewrites."),
            answering(TAILSCALE, "tailscale", "https://api.tailscale.com", "3 devices."),
            answering(SSH, "ssh", f"{MACHINE}:22", "Host key matches.", [MACHINE]),
            # The accounts the app is installed on, as the controller's probe reports them.
            answering(
                GITHUB,
                "github_app",
                "https://api.github.com",
                f"{len(work.REPOSITORIES)} repositories.",
                ["example"],
            ),
            answering("onepassword", "onepassword", "https://my.1password.com", "1 vault."),
            answering(BACKUPS, "r2", "https://backups.example.com", "Bucket example-backups."),
            # Two the controller holds and has no probe for, as it reports them.
            *(
                {**answering(ref, provider, endpoint, "No probe for this kind of connection."), "probed": False}
                for ref, provider, endpoint in (
                    ("acme", "acme", "https://acme.example.com/directory"),
                    ("events", "cloudflare_events", "wss://events.example.com/socket"),
                )
            ),
            *more,
        ],
        controller_id=CONTROLLER,
    )


# A machine HQ knows that the playbook worker has no login to, and a shell
# into a web host's account, whose sweep reads no Caddy route there.
PRINTER = "office-printer"
WEB_HOST = "web-host"


def unreached():
    """A printer on the LAN the playbook worker has no login to, so no
    playbook is offered or said to run there; and two shell connections, the
    machine's serving a Caddy route and the web host's serving none, so each
    is said to change only what it does."""

    ManagedResource.objects.create(
        key=PRINTER, kind="machine", spec={"name": PRINTER, "role": "Printer", "addresses": ["10.100.200.50"]}
    )
    connections(answering(WEB_HOST, "ssh", "203.0.113.20:22", "Host key matches.", [WEB_HOST]))
    store(
        "caddy.route",
        {"connection_ref": SSH, "domain": f"status.{ZONE}", "upstream": "localhost:3001", "to_requested_host": False},
    )


# Left to point out once the estate is settled (``LEFT_ON_PURPOSE`` in
# ``__init__``): the certificate whose renewal has not run, and on the edge
# the package source a release upgrade disabled and the security upgrades
# waiting since.
LEFT_ON_PURPOSE = (
    (RENEWAL_DUE.rule, Kind.CERTIFICATE.of(CERTIFICATE), CERTIFICATE),
    *((rule, Kind.MACHINE.of(EDGE)) for rule in ("package-source-disabled", "security-upgrades-waiting")),
)
# What the edge machine runs, and the names its Caddy hands to it or answers itself.
EDGE_CONTAINER = "uptime-kuma"
EDGE_IMAGE, EDGE_TAG = "louislam/uptime-kuma", "1.23.16"
EDGE_NAMES = (f"uptime.{ZONE}", f"health.{ZONE}")


def _edge_login():
    return answering(EDGE, "ssh", f"{tailnet_v4(EDGE)}:22", "Host key matches.", [EDGE])


def token_renewed():
    """The controller's next report of the connections the estate ends with,
    once the Cloudflare API token rolled over."""

    connections(_edge_login(), token_left=timedelta(days=365))


def edge():
    """An edge machine on the tailnet, approved as an exit node, whose Caddy
    hands ``uptime`` to a container by its name and answers ``health``
    itself, both declared: its page, its container's and the topology place
    both names on it, from the path each name's request takes."""

    address = tailnet_v4(EDGE)
    connections(_edge_login())
    uptime, health = EDGE_NAMES
    routes = {uptime: f"{EDGE_CONTAINER}:3001", health: ""}
    for name, upstream in routes.items():
        ManagedResource.objects.create(
            key=f"{name.split('.')[0]}-caddy",
            kind="caddy.route",
            spec={"connection_ref": EDGE, "domain": name, "upstream": upstream},
        )
    ManagedResource.objects.create(
        key=f"{EDGE_CONTAINER}-container",
        kind="portainer.container",
        spec={"connection_ref": PORTAINER, "host": EDGE, "name": EDGE_CONTAINER},
    )
    observe(ManagedResource.objects.filter(Q(kind="caddy.route", spec__connection_ref=EDGE) | Q(spec__host=EDGE)))
    store(
        "caddy.route",
        *(
            {"connection_ref": EDGE, "domain": name, "upstream": upstream, "to_requested_host": False}
            for name, upstream in routes.items()
        ),
    )
    amend(
        "tailscale.device",
        {
            "name": EDGE,
            "node_id": node_id(EDGE),
            "addresses": [address, tailnet_v6(EDGE)],
            "dns_name": magic_dns(EDGE),
            "os": "linux",
            "online": True,
            "tags": ["tag:server"],
            "authorized": True,
            "lock_key": network.lock_key(EDGE),
            "advertised_routes": sorted(EXIT_ROUTES),
            "enabled_routes": sorted(EXIT_ROUTES),
            # Updated already, so Tailscale offers it nothing.
            "client_version": "1.78.0-t4c2b7f3d5-g6f8a0b2c4",
            "last_handshake": iso(timedelta(minutes=1)),
        },
    )
    amend(
        "portainer.container",
        {
            "id": container_id(EDGE_CONTAINER),
            "name": EDGE_CONTAINER,
            "stack": EDGE_CONTAINER,
            "host": EDGE,
            "host_address": address,
            "connection_ref": PORTAINER,
            "image": f"{EDGE_IMAGE}:{EDGE_TAG}",
            "state": "running",
            "status": "Up 3 days",
            "ports": [3001],
            "network_mode": "bridge",
            "portainer_managed": False,
        },
    )
    # Its image as its registry publishes it, and its source's releases and
    # advisories, read with the rest.
    source = "https://github.com/louislam/uptime-kuma"
    amend(
        IMAGE_KIND,
        {
            "image": image_ref(EDGE_IMAGE).name,
            "tags": [EDGE_TAG],
            "digests": {EDGE_TAG: digest(EDGE_IMAGE, EDGE_TAG)},
            "source": source,
            "version": EDGE_TAG,
            "read_at": stamp(timedelta(hours=3)),
        },
    )
    amend(
        UPSTREAM_KIND,
        {
            "repository": source.removeprefix("https://github.com/"),
            "url": source,
            "releases": [
                {
                    "tag": EDGE_TAG,
                    "url": f"{source}/releases/tag/{EDGE_TAG}",
                    "published_at": stamp(timedelta(days=40)),
                }
            ],
            "advisories": [],
            "read_at": stamp(timedelta(hours=3)),
        },
    )
    amend("adguard.rewrite", *({"connection_ref": ADGUARD, "domain": name, "answer": address} for name in routes))
    # Two weeks after a release upgrade disabled its agent's package source:
    # the agent's update job failing on it, and security upgrades waiting.
    stated_health(
        EDGE,
        journal_errors=3,
        journal_errors_by_unit={"node-agent-update.service": 3},
        units_failed=["node-agent-update.service"],
        upgrades_waiting=14,
        security_upgrades=5,
        sources_disabled=["node-agent.sources.disabled"],
    )


def stated_health(machine, **said):
    """What the daily runs of the host health playbook stated of ``machine``
    a day and two hours ago, and two hours ago: up two weeks with its clock
    kept, and what ``said`` adds."""

    record = {
        "journal_errors": 0,
        "journal_errors_by_unit": {},
        "units_failed": [],
        "upgrades_waiting": 0,
        "security_upgrades": 0,
        "sources_disabled": [],
        "clock_synchronized": True,
        "ntp_enabled": True,
        "uptime_seconds": 14 * 86400,
        **said,
    }
    for ago in (timedelta(days=1, hours=2), timedelta(hours=2)):
        keep_stated({machine: {"host.health": [record]}}, read_at=timezone.now() - ago)


# Two host-network containers on the machine started only on demand, each
# declared with the port it answers and proxied by name: the one stopped is
# still listed, the one retired is not.
ON_DEMAND = {"log-viewer": (f"logs.{ZONE}", 8098, "exited"), "dns-report": (f"dns-report.{ZONE}", 8099, "")}


def retired(person: Principal):
    """The machine with an on-demand container stopped and another removed,
    each still proxied: the stopped one goes on serving its name, and the
    removed one's name lands on the machine alone, until its proxy host,
    whose removal ``person`` asked for, is gone too."""

    for name, (hostname, port, _state) in ON_DEMAND.items():
        ManagedResource.objects.create(
            key=f"{name}-container",
            kind="portainer.container",
            spec={
                "connection_ref": PORTAINER,
                "host": MACHINE,
                "name": name,
                "on_demand": True,
                "serves_ports": [port],
            },
        )
        ManagedResource.objects.create(key=f"{name}-proxy", kind="npm.proxy_host", spec=_route(hostname, port))
    amend(
        "portainer.container",
        *(
            {
                "id": container_id(name),
                "name": name,
                "stack": name,
                "host": MACHINE,
                "host_address": LAN,
                "connection_ref": PORTAINER,
                "image": f"registry.example.net/{name}:1.0",
                "state": state,
                "status": "Exited (0) 2 days ago",
                "ports": [],
                "network_mode": "host",
                "portainer_managed": False,
            }
            for name, (_hostname, _port, state) in ON_DEMAND.items()
            if state
        ),
    )
    amend(
        "npm.proxy_host",
        *({**_route(hostname, port), "access_list_id": 1} for hostname, port, _state in ON_DEMAND.values()),
    )
    amend(
        "adguard.rewrite",
        *({"connection_ref": ADGUARD, "domain": hostname, "answer": LAN} for hostname, _p, _s in ON_DEMAND.values()),
    )
    route = "dns-report-proxy"
    with doors.page("control_plane:detail", key=route):
        answer = run_capability(
            REMOVAL_CAPABILITY, {}, principal=person, target=route, idempotency_key="example-removal"
        ).answer
    if not answer["ok"]:
        raise RuntimeError(f"The estate's removal was refused: {answer}")


def proxy():
    """Nginx Proxy Manager: the routes, the certificate it serves and who may pass."""

    hosts = [hostname for hostname, *_rest in SERVICES]
    store(
        "npm.proxy_host",
        *({**_route(h, p), "access_list_id": 1, "access_policy": network.TAILNET_ONLY} for h, _c, p, _i in SERVICES),
    )
    store(
        "npm.certificate",
        {
            "connection_ref": PROXY_REF,
            "id": 1,
            "name": CERTIFICATE,
            "provider": "other",
            "domains": [f"*.{ZONE}"],
            "expires_on": (now() + CERTIFICATE_EXPIRES).isoformat(),
            "serves": hosts,
        },
        *(
            {
                "connection_ref": PROXY_REF,
                "id": number,
                "name": LEFT_OVER,
                "provider": provider,
                "domains": [LEFT_OVER],
                "expires_on": (now() - LEFT_OVER_LAPSED).isoformat(),
                "serves": [],
            }
            for number, provider in ((2, "letsencrypt"), (3, "other"))
        ),
    )
    store(
        "npm.access_list",
        {
            "connection_ref": PROXY_REF,
            "id": 1,
            "name": "tailnet only",
            "satisfy_any": False,
            "pass_auth": False,
            "clients": network.TAILNET_ONLY["clients"],
            "logins": [],
            "protects": hosts,
        },
    )
    for kind in ("npm.redirect", "npm.stream", "npm.dead_host"):
        store(kind)


def restart_unscheduled():
    """The machine's waiting restart, with none scheduled for it."""

    for kind in ("host.reboot", "host.edge_reboot"):
        amend(kind, change={"scheduled_action": "", "scheduled_at": ""})


def host():
    """What the host reports of itself: its firewall, perimeter, disks, restart and load."""

    # A kernel and a library installed two days ago wait on a restart, which is
    # scheduled for a quiet hour. The controller runs on the edge, so its own
    # reading and the edge receiver's are of one machine, and say the same.
    restart = {
        "pending": True,
        "since": stamp(timedelta(days=2)),
        "packages": ["linux-image-generic", "libc6"],
        "scheduled_action": "reboot",
        "scheduled_at": stamp(-timedelta(hours=7)),
        "read_at": stamp(),
    }
    store("host.reboot", restart)
    store("host.edge_reboot", {"connection_ref": SSH, **restart})
    # The machine's units are the controller's to judge; the playbook's
    # reading of it says what else it found.
    stated_health(MACHINE, upgrades_waiting=3)
    # Its last start, as the daily check of how it came back stated it: before the update it waits on.
    boot = {"system_state": "running", "came_back": True, "units_failed": [], "uptime_seconds": 40 * 86400}
    keep_stated({MACHINE: {"host.boot": [{**boot, "oom_kills": 0}]}}, read_at=timezone.now() - timedelta(hours=2))

    # A root a build has all but filled, beside a roomy boot partition.
    store(
        "host.filesystem",
        {"mount": "/", "free_bytes": 59_000_000, "total_bytes": 29 * 2**30, "read_at": stamp()},
        {"mount": "/boot", "free_bytes": 760 * 2**20, "total_bytes": 2**30, "read_at": stamp()},
    )
    store(
        "host.firewall",
        {
            "record": "interface-binding",
            "interface": "tailscale0",
            "accept_requires_interface": True,
            "foreign_interface_dropped": True,
            "read_at": stamp(),
        },
    )
    store(
        "host.perimeter",
        {
            "record": "perimeter",
            "connection_ref": SSH,
            "firewall_unit": "active",
            "public_addresses": [PUBLIC],
            "ports_checked": [22, 80, 443, 8000],
            "answered_publicly": [],
            "read_at": stamp(timedelta(minutes=9)),
        },
    )
    store(
        "registry.address",
        {
            "address": PUBLIC,
            "organization": "Prairie Fiber",
            "name": "PRAIRIE-RESIDENTIAL",
            "handle": "NET-198-51-100-0-1",
            "country": "US",
            "range": "198.51.100.0/24",
            "read_at": iso(timedelta(hours=3)),
        },
    )
    store(
        "dns.reverse",
        {
            "address": PUBLIC,
            "hostnames": ["static-198-51-100-7.example.net"],
            "read_at": iso(timedelta(hours=3)),
        },
    )
    # Last night's archive, copied off-site by the pass after it, beside the
    # three months the bucket's lock keeps.
    archived = timedelta(hours=7)
    store(
        BACKUP_KIND,
        {
            "connection_ref": BACKUPS,
            "bucket": "example-backups",
            "key": f"severino-hq-{stamp(archived).replace('-', '').replace(':', '')}.tar.gz.age",
            "size_bytes": 48_213_904,
            "uploaded_at": stamp(archived - timedelta(minutes=12)),
            "copies": 90,
        },
    )
    store("caddy.route")
    # Every request this week came from the laptop, through the proxy.
    store(
        "hq.request_path",
        {
            "address": LAPTOP,
            "device": node_id(LAPTOP_NAME),
            "channel": "tailnet",
            "carried": "direct",
            "forwarded_by": PROXY,
            "first_seen": iso(timedelta(days=120)),
            "last_seen": iso(),
            "count": 1_284,
            "window_start": iso(timedelta(days=7)),
        },
    )
    DashboardMachine.objects.create(machine=ManagedResource.objects.get(key=MACHINE), position=0)
    # The machine read through its Docker environment, as the controller
    # reports it: what its running containers take of it.
    _telemetry(now())
    _weather()


def _telemetry(read_at):
    keep(
        MACHINE_TELEMETRY,
        "key",
        {
            "key": MACHINE,
            "docker": {
                "cpu_percent": 12.0,
                "cores": 4,
                "memory_used": 4_123_000_000,
                "memory_total": 8_589_934_592,
                "storage": 41_000_000_000,
            },
        },
        read_at=read_at,
    )


# The hours ahead, as the weather service lists its periods: a showery
# afternoon that clears by evening.
_HOURS = (
    (58, 40, "Chance Light Rain Showers"),
    (59, 40, "Chance Light Rain Showers"),
    (60, 30, "Chance Light Rain Showers"),
    (60, 20, "Slight Chance Light Rain"),
    (58, 10, "Partly Cloudy"),
    (56, 5, "Partly Cloudy"),
    (54, 2, "Mostly Clear"),
    (53, 1, "Mostly Clear"),
    (52, 1, "Clear"),
    (51, 0, "Clear"),
    (50, 0, "Clear"),
    (49, 0, "Clear"),
)


_POINT = "40.0000,-90.0000"


def _weather():
    """The dashboard's forecast, in the shape the controller's weather
    reading reports one."""

    point = _POINT
    DashboardConfiguration.objects.update_or_create(
        pk=1, defaults={"weather_point": point, "weather_label": "Fairview"}
    )
    observed = now() - timedelta(minutes=14)
    first = localtime(observed).replace(minute=0, second=0, microsecond=0)
    hours = [
        {
            "start": (first + timedelta(hours=index)).isoformat(),
            "temperature": degrees,
            "temperature_unit": "F",
            "forecast": forecast,
            "chance": chance,
            "wind_speed": "10 to 15 mph",
            "wind_direction": "WSW",
        }
        for index, (degrees, chance, forecast) in enumerate(_HOURS)
    ]
    hours[0]["name"] = "This Afternoon"
    keep(WEATHER_KIND, "point", {"point": point, "city": "Fairview", "state": "IL", "hours": hours}, read_at=observed)


def glance_failed():
    """The machine's reading failed, as the controller reports one whose
    Docker environment Portainer cannot reach."""

    keep(MACHINE_TELEMETRY, "key", {"key": MACHINE, "refresh_failed": "network"}, read_at=now())


def glance_aged():
    """The machine's reading 22 minutes old, as the dashboard finds it when
    nobody has looked since: due again, and no fault."""

    _telemetry(now() - timedelta(minutes=22))


def glance_asked():
    """The machine's reading a day old and the forecast never read, each
    with a refresh the dashboard asked for itself still under way."""

    _telemetry(now() - timedelta(days=1))
    ProviderInventory.objects.filter(kind=WEATHER_KIND).delete()
    machine = ManagedResource.objects.get(key=MACHINE)
    cadence.ask(panels={f"machine-{machine.pk}": "Asked for a due reading", "weather": "Asked for a due reading"})


def refreshes_asked():
    """A refresh of a connection and of twenty kinds asked of the controller
    and not yet answered, as a burst of events leaves them."""

    kinds = [kind for kind, spec in OBSERVATIONS.items() if spec.provider and not reader_of(kind)][:20]
    cadence.ask(connection=PORTAINER)
    cadence.ask(reads=kinds)


def glance_unanswered():
    """The machine's reading 22 minutes old with the refresh the dashboard
    asked for five minutes ago still unanswered, so it is out of date."""

    glance_aged()
    machine = ManagedResource.objects.get(key=MACHINE)
    cadence.ask(panels={f"machine-{machine.pk}": "Asked for a due reading"})
    DashboardRefreshRequest.objects.update(requested_at=now() - timedelta(minutes=5))


def started(owner, ended: str) -> None:
    """The stopped on-demand container (``retired``) asked to start from its
    finding by ``owner``, and left as ``ended`` says: ``queued``, taken by
    the controller (``running``), or reported ``done`` or ``failed``, its
    reading not yet taken again."""

    key, capability = "log-viewer-container", "infrastructure.resource.start"
    found = estate_findings(principal=web_principal(owner), rule="route-to-stopped-container")
    link = next(link for finding in found for link in finding.offered if link.capability == capability)
    with doors.page("dashboard"):
        answer = run_capability(
            capability,
            {"reason": ""},
            principal=web_principal(owner),
            target=key,
            idempotency_key="example-start-log-viewer",
            # The workflow instance its press names, as its link sends it.
            instance=parse_qs(urlsplit(link.url).query)[INSTANCE][0],
        ).answer
    if not answer.get("ok"):
        raise RuntimeError(f"The estate's start was refused: {answer}")
    if ended == "queued":
        return
    with doors.controller("claim"):
        claimed = claim_next_operation(CONTROLLER, capabilities=(("portainer.container", "start"),))["operation"]
    if claimed is None:
        raise RuntimeError("The estate's start was not claimed.")
    if ended == "running":
        return
    generation = OperationRequest.objects.get(pk=claimed["id"]).input.get("generation")
    said = "log-viewer is running." if ended == "done" else "Docker refused to start log-viewer: port 8098 is in use."
    report = ControllerReport(success=ended == "done", observed_generation=generation, message=said)
    with doors.controller("report"):
        report_operation(claimed["id"], report, controller_id=CONTROLLER)
