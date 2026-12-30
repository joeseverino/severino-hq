"""Both machines as a hardened homelab runs them: each Caddy on its machine's own
network, every app behind it published on loopback alone, so Docker's ports say
neither which proxy answers nor, for an app beside it, what the app answers on."""

from datetime import timedelta
from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, DnsRecordRecord
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, NETWORK_KIND, RUNTIME_KIND
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.domains.control_plane.providers import record_spec
from hq.platform.application.known_hosts import OPERATORS

from . import docker, infra, network
from .names import (
    ADGUARD,
    BUILT,
    CLOUDFLARE,
    CONTAINERS,
    EDGE,
    EDGE_PORT,
    EDGE_PROXY,
    GITHUB_LOGIN,
    HOME_NAME,
    HOME_PORT,
    LAN,
    MACHINE,
    PORTAINER,
    SERVICES,
    SSH,
    VERSIONS,
    VIEWER_PHONE_NAME,
    ZONE,
    container_id,
    hexed,
    iso,
    stamp,
    tailnet_v4,
)
from .sweep import amend
from .work import APPS

LOOPBACK = "127.0.0.1"
# An app on the port the edge machine's app answers on too, whose site its Caddy asks the sign-in about first.
TWIN, TWIN_NAME = "grafana", f"graphs.{ZONE}"
# The port it is published at on the machine's own address, beside the app on loopback there.
SHARED_PORT = next(port for _name, app, port, _image in SERVICES if app == "forgejo")
# A device a name leads to that serves nothing HQ knows of.
DEVICE, DEVICE_NAME, DEVICE_ADDRESS = "printer", f"printer.{ZONE}", "10.100.200.60"
# The sign-in proxy, and a name of the DNS server's own page behind it, both on
# the machine's network: git alone says where each answers.
# Its name is a level below the wildcard HQ issues, so Caddy serves its own.
GATE, GATE_NAME, GATE_PORT = "oauth2-proxy", f"dns.home.{ZONE}", 4180
# A name whose requests go to one app or the other by their path, so neither is its app.
SHARED_NAME, SHARED = f"media.{ZONE}", ("immich", "jellyfin")
# The proxy the machine ran before its Caddy, stopped and kept.
# Its own page's name still leads to the machine, whose Caddy serves no such site.
FORMER_PROXY, FORMER_NAME = "nginx-proxy-manager", f"proxy.{ZONE}"
# An app whose name its Caddy still forwards to, stopped.
DOWN, DOWN_NAME, DOWN_PORT = "linkding", f"links.{ZONE}", 9090
# A port the machine's honeypot listens on at its own address, beside the app published there on loopback.
TRAPPED_PORT = next(port for name, port, _image in CONTAINERS if name == BUILT)
# A name the edge machine's Caddy answers itself.
ANSWERED_NAME = f"status.{ZONE}"
# A domain every request of which is sent on to the site.
MOVED = network.NEIGHBOR
# The site's own demo, which GitHub serves.
PAGES_NAME = f"demo.{ZONE}"
PAGES_HOST = next(host for host, name in OPERATORS if name == "GitHub Pages")
# The address Cloudflare gives the record of a name a Worker answers (RFC 6666's discard prefix).
DISCARD = "100::"

# Each container added: its image, whether it runs, its network, its published port and what its image exposes.
ADDED: dict[str, tuple[str, bool, str, tuple[int, ...], tuple[int, ...]]] = {
    TWIN: (f"grafana/grafana:{VERSIONS['grafana']}", True, "bridge", (EDGE_PORT,), (3000,)),
    DOWN: (f"sissbruecker/linkding:{VERSIONS['linkding']}", False, "bridge", (DOWN_PORT,), (9090,)),
    GATE: (f"quay.io/oauth2-proxy/oauth2-proxy:{VERSIONS['oauth2-proxy']}", True, "host", (), ()),
    FORMER_PROXY: (f"jc21/nginx-proxy-manager:{VERSIONS['nginx-proxy-manager']}", False, "host", (), (80, 81, 443)),
}


def behind_loopback():
    """The estate's two machines so run, with a name for each way one is
    served: by an app, by one that is stopped, by one behind a sign-in, by the proxy itself, by
    a Worker behind the record its provider keeps for it, and by GitHub. One
    path of the site is behind a sign-in, HQ's last backup off-site is days old,
    and one phone is away."""

    for name, *_rest in ADDED.items():
        spec: dict[str, Any] = {"connection_ref": PORTAINER, "host": MACHINE, "name": name}
        ManagedResource.objects.create(key=f"{name}-container", kind=CONTAINER_KIND, spec=spec)
    amend(CONTAINER_KIND, *(_listed(name) for name in ADDED))
    amend(RUNTIME_KIND, *(_run(name) for name in ADDED))
    amend("portainer.compose_project", docker.stack(GATE))
    amend("github.repository", change=_in_git, repository=f"example/{APPS}")
    network.trapped(TRAPPED_PORT)
    for proxy in (docker.FRONT_DOOR, EDGE_PROXY):
        amend(CONTAINER_KIND, change={"ports": [], "network_mode": "host"}, name=proxy)
        run = {"network_mode": "host", "port_bindings": [], "exposed_ports": [80, 443, 2019]}
        amend(RUNTIME_KIND, change=run, container=proxy)
    amend(RUNTIME_KIND, change=_on_loopback, host=MACHINE)
    beside = {"container_port": "3000/tcp", "host_ip": LAN, "host_port": str(SHARED_PORT)}
    amend(RUNTIME_KIND, change=lambda held: {**held, "port_bindings": [*held["port_bindings"], beside]}, container=TWIN)
    amend(NETWORK_KIND, change=lambda held: {**held, "containers": [*({*held["containers"]} - {docker.FRONT_DOOR})]})
    _routes()
    _records()
    amend(ACCESS_APP_KIND, _sign_in("Site admin", f"{ZONE}/admin*"))
    amend(BACKUP_KIND, change={"uploaded_at": stamp(timedelta(days=5))})
    amend("tailscale.device", change={"online": False, "last_seen": iso(timedelta(days=40))}, name=VIEWER_PHONE_NAME)
    infra.observe(ManagedResource.objects.filter(key__in=[f"{name}-container" for name in ADDED]))


def _sign_in(name, domain):
    return {
        "connection_ref": CLOUDFLARE,
        "account_id": "0123abcd",
        "id": hexed("access-app", name, length=32),
        "name": name,
        "type": "self_hosted",
        "domain": domain,
        "session_duration": "24h",
    }


def _listed(name):
    image, running, mode, ports, _exposed = ADDED[name]
    return docker.on_machine(
        id=container_id(name),
        name=name,
        stack=name,
        image=docker.pinned(image),
        state="running" if running else "exited",
        status="Up 12 days" if running else "Exited (0) 12 days ago",
        ports=list(ports) if running else [],
        network_mode=mode,
        portainer_managed=False,
    )


def _run(name):
    _image, running, mode, ports, exposed = ADDED[name]
    return docker.on_machine(
        container=name,
        stack=name,
        service=name,
        **docker.KEPT | {"network_mode": mode, "user": "" if not running else "1000:1000"},
        privileged=False,
        port_bindings=[
            {"container_port": f"{exposed[0]}/tcp", "host_ip": LOOPBACK, "host_port": str(port)} for port in ports
        ],
        exposed_ports=list(exposed),
    )


def _in_git(record):
    said = {"path": f"compose/{GATE}/compose.yaml", "service": GATE, "image": docker.pinned(ADDED[GATE][0])}
    asked = {"health": f"http://{LOOPBACK}:{GATE_PORT}", "sign_in_client": "example-sites"}
    return {
        **record,
        "compose": [*record["compose"], said["path"]],
        "compose_images": [*record["compose_images"], said | asked],
    }


def _on_loopback(record):
    bound = [{**each, "host_ip": LOOPBACK} for each in record.get("port_bindings", ())]
    return {**record, "port_bindings": bound}


def _routes():
    """Each name's route, to loopback on the machine whose Caddy holds it."""

    for hostname, _container, port, _image in SERVICES:
        amend("caddy.route", change={"upstream": f"{LOOPBACK}:{port}"}, domain=hostname)
    amend("caddy.route", change={"upstream": f"{LOOPBACK}:{HOME_PORT}"}, domain=HOME_NAME)
    added = {
        TWIN_NAME: (SSH, EDGE_PORT),
        DOWN_NAME: (SSH, DOWN_PORT),
        GATE_NAME: (SSH, docker.HOST_NETWORK_PORT),
        ANSWERED_NAME: (EDGE, None),
        SHARED_NAME: (SSH, None),
    }
    amend(
        "caddy.route",
        *(
            {
                **infra.route(hostname, port),
                "connection_ref": ref,
                "upstream": f"{LOOPBACK}:{port}" if port else "",
            }
            for hostname, (ref, port) in added.items()
        ),
    )
    for name in (TWIN_NAME, GATE_NAME):
        amend("caddy.route", change={"sign_ins": [f"{LOOPBACK}:{GATE_PORT}"]}, domain=name)
    ports = {container: port for _name, container, port, _image in SERVICES}
    amend("caddy.route", change={"several": [f"{LOOPBACK}:{ports[each]}" for each in SHARED]}, domain=SHARED_NAME)
    device = network.rewrite(DEVICE_NAME) | {"answer": DEVICE_ADDRESS}
    infra.observe(
        [network.declare_rewrite(FORMER_PROXY, network.rewrite(FORMER_NAME)), network.declare_rewrite(DEVICE, device)]
    )
    own = {"name": GATE_NAME, "domains": [GATE_NAME]}
    amend("caddy.route", change=lambda held: {**held, "certificate": held["certificate"] | own}, domain=GATE_NAME)
    amend(
        "adguard.rewrite",
        network.rewrite(FORMER_NAME),
        device,
        *(
            {"connection_ref": ADGUARD, "domain": hostname, "answer": LAN if ref == SSH else tailnet_v4(EDGE)}
            for hostname, (ref, _port) in added.items()
        ),
    )


def _records():
    """The public records of the names answered outside the machines."""

    amend(
        "cloudflare.redirect",
        {
            "zone": MOVED,
            "source": "rule",
            "hostnames": [MOVED, f"*.{MOVED}"],
            "target": f"https://{ZONE}",
            "target_host": ZONE,
        }
        | {"status_code": 301},
    )
    for key, fields in (
        ("moved", (MOVED, "A", "192.0.2.1", None, True)),
        ("site", (ZONE, "AAAA", DISCARD, None, True)),
        ("demo", (PAGES_NAME, "CNAME", f"{GITHUB_LOGIN}.{PAGES_HOST}", None, False)),
    ):
        record = network.record(*fields) | ({"zone": MOVED} if fields[0] == MOVED else {})
        amend("cloudflare.dns_record", record)
        declared = ManagedResource.objects.create(
            key=f"{network.ZONE_KEY}-{key}",
            kind="cloudflare.dns_record",
            spec=record_spec("cloudflare.dns_record", DnsRecordRecord(**record)),
        )
        infra.observe([declared])
