"""The machine, every name it serves, the certificate in front of them, and
the connections HQ reads them through."""

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from django.utils import timezone
from django.utils.timezone import localtime

from hq.domains.control_plane.models import (
    DashboardConfiguration,
    DashboardMachine,
    InboundSource,
    ManagedResource,
    OperationRequest,
    ProviderConnection,
)
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.glance import GLANCE_EVERY, MACHINE_KIND as MACHINE_TELEMETRY, WEATHER_KIND
from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.domains.control_plane.observations.tailscale import EXIT_ROUTES
from hq.domains.control_plane.provider_adapters.contracts import NETWORK_FAILURE
from hq.domains.control_plane.provider_adapters.tls import CertificateRenewal
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import WHOLE, clean_refused_parts
from hq.platform.application import cadence, reading_due, readings
from hq.platform.application.conditions import READY, Condition
from hq.platform.application.inbound_events import channel
from hq.platform.application.inventory import keep, keep_stated
from hq.platform.application.outbound_work import reader_of
from hq.platform.application.report_testing import certificate_until, report_connections
from hq.platform.core.audit import stamped
from hq.platform.core.models import Arrival, UpstreamReading
lazy from hq.platform.application.capabilities import run_capability
lazy from hq.platform.application.connections.credential_sight import fed_kinds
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

from . import docker, doors, network, work
from .names import (
    ADGUARD,
    BACKUPS,
    CLOUDFLARE,
    CONTAINERS,
    CONTROLLER,
    DEVICES,
    EDGE,
    EDGE_AGENT,
    EDGE_CONTAINER,
    EDGE_CONTAINERS,
    EDGE_NAME,
    EDGE_PORT,
    FORGEJO,
    GITHUB,
    HOME_PORT,
    HQ,
    LAN,
    LAPTOP,
    LAPTOP_NAME,
    MACHINE,
    PORTAINER,
    PROXY,
    PUBLIC,
    SERVERS,
    SERVERS_URL,
    SERVICES,
    SOCKET_PROXY,
    SSH,
    TAILNET,
    TAILNET6,
    TAILSCALE,
    ZONE,
    backed_up,
    container_id,
    days_back,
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
CERTIFICATE_EXPIRES = timedelta(days=68)
# How long a silent connection has gone unread, short of every kind's tolerance.
UNREAD_FOR = timedelta(hours=8)
# Whom each route lets in: the tailnet, and the machine itself.
TAILNET_ONLY = ["100.64.0.0/10", "127.0.0.0/8"]


def declare():
    ManagedResource.objects.create(
        key=MACHINE,
        kind="machine",
        spec={"name": MACHINE, "role": "Docker host", "addresses": [LAN, TAILNET, TAILNET6]},
    )
    network.declare_rewrites()
    for container, _port, _image in CONTAINERS:
        spec: dict[str, Any] = {"connection_ref": PORTAINER, "host": MACHINE, "name": container}
        if container == SOCKET_PROXY:
            spec["by_design"] = {"no-docker-socket": "Portainer reads Docker through it."}
        ManagedResource.objects.create(key=f"{container}-container", kind="portainer.container", spec=spec)
    ManagedResource.objects.create(
        key=CERTIFICATE,
        kind="tls.certificate",
        spec={
            "certificate_name": CERTIFICATE,
            "domains": [f"*.{ZONE}"],
            "install_on": [SSH, "onepassword"],
        },
    )
    # The machine's tailnet device, a second record of the one machine.
    ManagedResource.objects.create(
        key=f"{MACHINE}-device",
        kind="tailscale.device",
        spec={"connection_ref": TAILSCALE, "node_id": node_id(MACHINE), "name": MACHINE},
    )
    # One certificate installed in two places: the Caddy on the machine,
    # reached over SSH, and a vault item.
    for ref, place in (
        (SSH, {"kind": "caddy", "verify_domains": [HQ]}),
        ("onepassword", {"kind": "onepassword", "vault": "Certificates", "item": CERTIFICATE}),
    ):
        ManagedResource.objects.create(
            key=f"{ref}-certificate-target",
            kind="tls.delivery_target",
            spec={"connection_ref": ref, "name": CERTIFICATE, "certificate_resource": CERTIFICATE, **place},
        )
    network.declare_zone()
    observe(ManagedResource.objects.all())


def observe(declared):
    """One sweep read each of ``declared`` just now, and found it as declared.

    The certificate holds what its last apply reported, and the domain also
    carries the connection its read came through."""

    for record in declared:
        ManagedResource.objects.filter(pk=record.pk).update(
            last_observed_at=now(),
            observed_generation=1,
            conditions=[{"type": READY, "status": True, "reason": "Reconciled", "message": ""}],
            **_certificate_until(now() + CERTIFICATE_EXPIRES)
            if record.key == CERTIFICATE
            else {"status": record.spec | ({"connection_ref": CLOUDFLARE} if record.key == network.ZONE_KEY else {})},
        )


def _certificate_until(expires: datetime) -> dict[str, Any]:
    """What HQ keeps of a 90-day certificate served until ``expires``."""

    issued = expires - timedelta(days=90)
    return certificate_until(expires, issuer="Let's Encrypt", not_before=issued.isoformat())


def certificate_expires_in(days: int) -> None:
    """The certificate HQ issues, as its last issue reported it, ``days`` from expiring."""

    ManagedResource.objects.filter(key=CERTIFICATE).update(**_certificate_until(now() + timedelta(days=days)))


def connections_unused() -> None:
    """The ACME account and the events socket before HQ used either: the
    certificate it issues not issued yet, and the event listener never heard."""

    ManagedResource.objects.filter(key=CERTIFICATE).update(status={}, renewal=None)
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
        until = _certificate_until(now() + timedelta(days=90))
        ready: list[Condition] = [{"type": READY, "status": True, "reason": "Renewed", "message": ""}]
        report = ControllerReport(
            success=True,
            observed_generation=record.generation,
            status=until["status"],
            conditions=ready,
            renewal=CertificateRenewal(**until["renewal"]),
        )
    else:
        said = "DNS-01 challenge for example.com failed: the TXT record was not found."
        report = ControllerReport(success=False, observed_generation=record.generation, message=said)
    with doors.controller("report"):
        report_operation(claimed["id"], report, controller_id=CONTROLLER)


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


def connections(*more):
    """Each connection the controller reports, and ``more`` beside them."""

    # Each was allowed to manage its records as it was made.
    made = days_back(410, "connections")
    with stamped(lambda *_: {"created_at": made}):
        report_connections(
            [
                answering(
                    PORTAINER,
                    "portainer",
                    f"https://{LAN}:{HOME_PORT}",
                    "2 of 2 environments reachable.",
                    [MACHINE, EDGE],
                ),
                {
                    **answering(
                        CLOUDFLARE, "cloudflare_api", "https://api.cloudflare.com/client/v4", "1 zone.", [ZONE]
                    ),
                    "expires_at": (timezone.now() + timedelta(days=310)).isoformat(),
                },
                answering(ADGUARD, "adguard", f"http://{LAN}:3080", f"{len(SERVICES) + 2} rewrites."),
                answering(TAILSCALE, "tailscale", "https://api.tailscale.com", f"{len(DEVICES)} devices."),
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
                answering(FORGEJO, "forgejo", SERVERS_URL.removesuffix(f"/{SERVERS}"), SERVERS),
                answering(BACKUPS, "r2", "https://0123abcd.r2.cloudflarestorage.com", "Bucket example-backups."),
                # Two the controller holds and has no probe for, as it reports them.
                *(
                    {**answering(ref, provider, endpoint, ""), "probed": False}
                    for ref, provider, endpoint in (
                        ("acme", "acme", "https://acme-v02.api.letsencrypt.org/directory"),
                        ("events", "cloudflare_events", "wss://hq-events.example.workers.dev/socket"),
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
    machine's serving Caddy routes and the web host's serving none, so each
    is said to change only what it does."""

    ManagedResource.objects.create(
        key=PRINTER, kind="machine", spec={"name": PRINTER, "role": "Printer", "addresses": ["10.100.200.50"]}
    )
    connections(answering(WEB_HOST, "ssh", "203.0.113.20:22", "Host key matches.", [WEB_HOST]))


def _edge_login():
    return answering(EDGE, "ssh", f"{tailnet_v4(EDGE)}:22", "Host key matches.", [EDGE])


AGENT_READS = "Portainer reads Docker through it."


def edge():
    """A second server whose Caddy HQ manages, on the tailnet with no public
    address and approved as an exit node, handing ``uptime`` to a container by
    its name and to the tailnet alone: its page, its container's and the
    topology place the name on it, from the path the name's request takes. It
    has no perimeter to test, and its receiver says it waits on no restart."""

    address = tailnet_v4(EDGE)
    connections(_edge_login())
    route = {"connection_ref": EDGE, "domain": EDGE_NAME, "upstream": f"{EDGE_CONTAINER}:{EDGE_PORT}"}
    for name, _ports, _image in EDGE_CONTAINERS:
        ManagedResource.objects.create(
            key=f"{name}-container",
            kind="portainer.container",
            spec={"connection_ref": PORTAINER, "host": EDGE, "name": name}
            | ({"by_design": {"no-docker-socket": AGENT_READS}} if name == EDGE_AGENT else {}),
        )
    observe(ManagedResource.objects.filter(spec__host=EDGE))
    # The certificate installed there too, which its Caddy serves.
    ManagedResource.objects.create(
        key=f"{EDGE}-certificate-target",
        kind="tls.delivery_target",
        spec={
            "connection_ref": EDGE,
            "name": f"{CERTIFICATE}-{EDGE}",
            "certificate_resource": CERTIFICATE,
            "kind": "caddy",
            "verify_domains": [EDGE_NAME],
        },
    )
    certificate = ManagedResource.objects.get(key=CERTIFICATE)
    certificate.spec = {**certificate.spec, "install_on": [*certificate.spec["install_on"], EDGE]}
    certificate.save(update_fields=["spec"])
    held = {"connection_ref": ADGUARD, "domain": EDGE_NAME, "answer": address}
    observe([network.declare_rewrite(EDGE_NAME.replace(".", "-"), held)])
    amend("portainer.environment", docker.edge_environment())
    amend("caddy.route", {**route, "to_requested_host": False, "admits": TAILNET_ONLY})
    store("host.edge_reboot", {"connection_ref": EDGE, **NO_RESTART, "read_at": stamp()})
    amend(
        "host.perimeter",
        {
            "record": "perimeter",
            "connection_ref": EDGE,
            "firewall_unit": "inactive",
            "public_addresses": [],
            "ports_checked": [22, 80, 443],
            "answered_publicly": [],
            "read_at": stamp(timedelta(minutes=9)),
        },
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
            "tags": ["tag:edge"],
            "authorized": True,
            "lock_key": network.lock_key(EDGE),
            "advertised_routes": sorted(EXIT_ROUTES),
            "enabled_routes": sorted(EXIT_ROUTES),
            # Updated already, so Tailscale offers it nothing.
            "client_version": network.CLIENT_VERSION,
            "last_handshake": iso(timedelta(minutes=1)),
            "direct_endpoint": "203.0.113.61:41641",
            "rx_bytes": 211_812_352,
            "tx_bytes": 96_468_992,
        },
    )
    amend(
        "portainer.container",
        *(
            {
                "id": container_id(name),
                "name": name,
                "stack": name,
                "host": EDGE,
                "host_address": address,
                "connection_ref": PORTAINER,
                "image": docker.pinned(image),
                "state": "running",
                "status": "Up 9 days (healthy)",
                "ports": list(ports),
                "network_mode": "bridge",
                "portainer_managed": False,
            }
            for name, ports, image in EDGE_CONTAINERS
        ),
    )
    amend(
        RUNTIME_KIND,
        *(
            {
                "connection_ref": PORTAINER,
                "environment_id": 2,
                "host": EDGE,
                "host_address": address,
                "container": name,
                "stack": name,
                "service": name,
                **docker.KEPT,
                "privileged": False,
                "started_at": iso(timedelta(days=9, hours=5)),
                "mounts": [docker.SOCKET] if name == EDGE_AGENT else [],
            }
            for name, _ports, _image in EDGE_CONTAINERS
        ),
    )
    amend("adguard.rewrite", held)
    stated_health(EDGE)


# How long each machine has run, whichever reading says it.
UP_FOR = timedelta(days=40)
# A machine as the host health playbook states it: nothing failed and its clock kept.
HEALTHY = {
    "journal_errors": 0,
    "journal_errors_by_unit": {},
    "units_failed": [],
    "upgrades_waiting": 0,
    "security_upgrades": 0,
    "sources_disabled": [],
    "clock_synchronized": True,
    "ntp_enabled": True,
    "uptime_seconds": int(UP_FOR.total_seconds()),
}


def stated_health(machine):
    """What the daily runs of the host health playbook stated of ``machine``
    a day and two hours ago, and two hours ago (``HEALTHY``)."""

    for ago in (timedelta(days=1, hours=2), timedelta(hours=2)):
        keep_stated({machine: {"host.health": [HEALTHY]}}, read_at=timezone.now() - ago)


# Two containers of the machine that do not run, each proxied by name: the one stopped is
# still listed, the one retired is not.
ON_DEMAND = {"log-viewer": (f"logs.{ZONE}", 8098, "exited"), "dns-report": (f"dns-report.{ZONE}", 8099, "")}


def retired(person: Principal):
    """The machine with one container stopped and another removed,
    each still proxied: the stopped one goes on serving its name, and the
    removed one's name lands on the machine alone, until its record, whose
    removal ``person`` asked for, is gone too."""

    record = "dns-report-dns"
    for name in ON_DEMAND:
        ManagedResource.objects.create(
            key=f"{name}-container",
            kind="portainer.container",
            spec={
                "connection_ref": PORTAINER,
                "host": MACHINE,
                "name": name,
            },
        )
    ManagedResource.objects.create(
        key=record, kind="adguard.rewrite", spec={"domain": ON_DEMAND["dns-report"][0], "answer": LAN}
    )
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
                "network_mode": "bridge",
                "portainer_managed": False,
            }
            for name, (_hostname, _port, state) in ON_DEMAND.items()
            if state
        ),
    )
    # Docker keeps the binding of one that is stopped.
    amend(
        "portainer.runtime",
        *(
            docker.on_machine(
                container=name,
                stack=name,
                service=name,
                **docker.KEPT,
                port_bindings=[{"container_port": f"{port}/tcp", "host_ip": LAN, "host_port": str(port)}],
            )
            for name, (_hostname, port, state) in ON_DEMAND.items()
            if state
        ),
    )
    amend("caddy.route", *(route(hostname, port) for hostname, port, _state in ON_DEMAND.values()))
    amend(
        "adguard.rewrite",
        *({"connection_ref": ADGUARD, "domain": hostname, "answer": LAN} for hostname, _p, _s in ON_DEMAND.values()),
    )
    with doors.page("control_plane:detail", key=record):
        ran = run_capability(REMOVAL_CAPABILITY, {}, principal=person, target=record, idempotency_key="example-removal")
    doors.done(ran)


def route(hostname, port):
    """A route of the machine's Caddy, served with the certificate HQ installs there."""

    return {
        "connection_ref": SSH,
        "domain": hostname,
        "upstream": f"{LAN}:{port}",
        "to_requested_host": False,
        "admits": TAILNET_ONLY,
        "certificate": {
            "name": f"*.{ZONE}",
            "provider": "Let's Encrypt",
            "domains": [f"*.{ZONE}"],
            "expires_on": (now() + CERTIFICATE_EXPIRES).isoformat(),
        },
    }


def proxy():
    """The machine's Caddy: a route for each name it serves, and what it says of itself (``site_steps.holds``)."""

    store("caddy.server")
    store("caddy.route", *(route(hostname, port) for hostname, _container, port, _image in SERVICES))


NO_RESTART = {"pending": False, "since": "", "packages": [], "scheduled_action": "", "scheduled_at": ""}


def _restart(**said):
    """What the machine says of a restart, as ``said`` adds to one that waits
    for nothing. The controller runs on it, so root's reading is the one taken
    of it: its receiver is asked of no restart."""

    store("host.reboot", {**NO_RESTART, **said, "read_at": stamp()})


def restart_waiting():
    """A kernel and a library installed two days ago waiting on the machine's restart, none scheduled."""

    _restart(pending=True, since=stamp(timedelta(days=2)), packages=["linux-image-generic", "libc6"])


# The server's root, which holds the photos and the media.
DISK = 1_832 * 2**30


def _disks(free):
    """The machine's root with ``free`` bytes left, beside a roomy boot partition."""

    store(
        "host.filesystem",
        {"mount": "/", "free_bytes": free, "total_bytes": DISK, "read_at": stamp()},
        {"mount": "/boot", "free_bytes": 760 * 2**20, "total_bytes": 2**30, "read_at": stamp()},
    )


def root_filled():
    """The machine's root all but filled by a build."""

    _disks(59_000_000)


def host():
    """What the host reports of itself: its firewall, perimeter, disks, restart and load."""

    _restart()
    stated_health(MACHINE)
    # Its last start, as the daily check of how it came back stated it.
    boot = {
        "system_state": "running",
        "came_back": True,
        "units_failed": [],
        "uptime_seconds": HEALTHY["uptime_seconds"],
    }
    keep_stated({MACHINE: {"host.boot": [{**boot, "oom_kills": 0}]}}, read_at=timezone.now() - timedelta(hours=2))

    _disks(1_107 * 2**30)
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
    archived = backed_up()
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
    # Every request this week came from the laptop, through the proxy.
    Arrival.objects.create(
        source=node_id(LAPTOP_NAME),
        address=LAPTOP,
        channel="tailnet",
        carried="direct",
        forwarded_by=PROXY,
        first_seen=now() - timedelta(days=120),
        last_seen=now(),
        count=1_284,
        window_start=now() - timedelta(days=6),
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
                "memory_used": docker.MEMORY_USED,
                "memory_total": 8_589_934_592,
            },
        },
        read_at=read_at,
    )
    _panel_read(MACHINE_TELEMETRY, MACHINE, read_at)


def _panel_read(kind, subject, read_at):
    """The row of a dashboard panel's reading, as the read at ``read_at`` left it."""

    for subjects in ((), (subject,)):
        reading_due.sync(kind, subjects)
    reading_due.settle(reading_due.of(kind, (subject,)), read_at, read_at + GLANCE_EVERY)


def _glance_asked(*panels):
    """A refresh of each of ``panels``, by its kind and what of it, asked as the dashboard opened."""

    cadence.ask(panels=dict.fromkeys(panels, "Homelab"), doorbell="glance")


# The hours ahead, as the weather service lists its periods: showers
# that clear.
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
    hours[0]["name"] = ("Overnight", "This Morning", "This Afternoon", "Tonight")[first.hour // 6]
    keep(WEATHER_KIND, "point", {"point": point, "city": "Fairview", "state": "IL", "hours": hours}, read_at=observed)
    _panel_read(WEATHER_KIND, point, observed)


def unread(ref: str):
    """The connection ``ref`` stopped answering ``UNREAD_FOR`` ago: each kind
    it reads keeps what it last read, and every other connection answers."""

    read_at, failed = timezone.now() - UNREAD_FOR, "The service is unreachable."
    silent = ProviderConnection.objects.get(connection_ref=ref)
    silent.reachable, silent.detail, silent.failure = False, failed, NETWORK_FAILURE
    silent.save()
    refused = {"part": WHOLE, "connection_ref": ref, "scope": "", "refusal": NETWORK_FAILURE, "reason": failed}
    for kind in fed_kinds(silent.provider):
        ProviderInventory.objects.filter(kind=kind).update(
            reachable=False,
            error=failed,
            observed_at=read_at,
            refused_parts=clean_refused_parts(kind, [refused]),
        )
        ManagedResource.objects.filter(kind=kind).update(last_observed_at=read_at)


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
    point = DashboardConfiguration.objects.get().weather_point
    _glance_asked((MACHINE_TELEMETRY, MACHINE), (WEATHER_KIND, point))


def refreshes_asked():
    """A refresh of a connection and of twenty kinds asked of the controller
    and not yet answered, as a burst of events leaves them."""

    kinds = [kind for kind, spec in OBSERVATIONS.items() if spec.provider and not reader_of(kind)][:20]
    cadence.ask(connections=(PORTAINER,))
    cadence.ask(reads=kinds)


def glance_unanswered():
    """The machine's reading 22 minutes old with the refresh the dashboard
    asked for five minutes ago still unanswered, so it is out of date."""

    glance_aged()
    reading_due.ask(MACHINE_TELEMETRY, (MACHINE,), now() - timedelta(minutes=5))


def started(owner, ended: str) -> None:
    """The stopped on-demand container (``retired``) asked to start from its
    finding by ``owner``, and left as ``ended`` says: ``queued``, taken by
    the controller (``running``), or reported ``done`` or ``failed``, its
    reading not yet taken again."""

    key, capability = "log-viewer-container", "infrastructure.resource.start"
    found = estate_findings(principal=web_principal(owner), rule="route-to-stopped-container")
    link = next(link for finding in found for link in finding.offered if link.capability == capability)
    with doors.page("dashboard"):
        ran = run_capability(
            capability,
            {"reason": ""},
            principal=web_principal(owner),
            target=key,
            idempotency_key="example-start-log-viewer",
            # The workflow instance its press names, as its link sends it.
            instance=parse_qs(urlsplit(link.url).query)[INSTANCE][0],
        )
    doors.done(ran)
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
