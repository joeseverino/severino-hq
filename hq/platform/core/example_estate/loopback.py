"""Both machines as a hardened homelab runs them: each Caddy on its machine's own
network, every app behind it published on loopback alone, so Docker's ports say
neither which proxy answers nor, for an app beside it, what the app answers on."""

from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.cloudflare import DnsRecordRecord
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, NETWORK_KIND, RUNTIME_KIND
from hq.domains.control_plane.providers import record_spec
from hq.platform.application.known_hosts import OPERATORS

from . import docker, infra, network
from .names import (
    ADGUARD,
    EDGE,
    EDGE_NAME,
    EDGE_PORT,
    EDGE_PROXY,
    GITHUB_LOGIN,
    LAN,
    MACHINE,
    PORTAINER,
    SERVICES,
    SSH,
    ZONE,
    container_id,
    tailnet_v4,
)
from .sweep import amend

LOOPBACK = "127.0.0.1"
# An app on the port the edge machine's app answers on too.
TWIN, TWIN_NAME = "grafana", f"graphs.{ZONE}"
# A sign-in in front of the DNS server's own page, on the machine's network,
# whose image exposes nothing: HQ reads that it runs, not what it answers on.
# Its name is a level below the wildcard HQ issues, so Caddy serves its own.
GATE, GATE_NAME, GATE_PORT = "oauth2-proxy", f"dns.home.{ZONE}", 4180
# The proxy the machine ran before its Caddy, stopped and kept.
# Its own page's name still leads to the machine, whose Caddy serves no such site.
FORMER_PROXY, FORMER_NAME = "nginx-proxy-manager", f"proxy.{ZONE}"
# An app whose name its Caddy still forwards to, stopped.
DOWN, DOWN_NAME, DOWN_PORT = "linkding", f"links.{ZONE}", 9090
# A name the edge machine's Caddy answers itself.
ANSWERED_NAME = f"status.{ZONE}"
# The site's own demo, which GitHub serves.
PAGES_NAME = f"demo.{ZONE}"
PAGES_HOST = next(host for host, name in OPERATORS if name == "GitHub Pages")
# The address Cloudflare gives the record of a name a Worker answers (RFC 6666's discard prefix).
DISCARD = "100::"

# Each container added: its image, whether it runs, its network, its published port and what its image exposes.
ADDED: dict[str, tuple[str, bool, str, tuple[int, ...], tuple[int, ...]]] = {
    TWIN: ("grafana/grafana:11.3.1", True, "bridge", (EDGE_PORT,), (3000,)),
    DOWN: ("sissbruecker/linkding:1.36.0", False, "bridge", (DOWN_PORT,), (9090,)),
    GATE: ("quay.io/oauth2-proxy/oauth2-proxy:v7.7.1", True, "host", (), ()),
    FORMER_PROXY: ("jc21/nginx-proxy-manager:2.12.1", False, "host", (), (80, 81, 443)),
}


def behind_loopback():
    """The estate's two machines so run, with a name for each way one is
    served: by an app, by one that is stopped, by one whose port nothing says, by the proxy itself, by
    a Worker behind the record its provider keeps for it, and by GitHub."""

    for name, *_rest in ADDED.items():
        spec: dict[str, Any] = {"connection_ref": PORTAINER, "host": MACHINE, "name": name}
        if name == FORMER_PROXY:
            spec["serves_ports"] = [80, 443, 81]
        ManagedResource.objects.create(key=f"{name}-container", kind=CONTAINER_KIND, spec=spec)
    amend(CONTAINER_KIND, *(_listed(name) for name in ADDED))
    amend(RUNTIME_KIND, *(_run(name) for name in ADDED))
    for proxy in (docker.FRONT_DOOR, EDGE_PROXY):
        amend(CONTAINER_KIND, change={"ports": [], "network_mode": "host"}, name=proxy)
        run = {"network_mode": "host", "port_bindings": [], "exposed_ports": [80, 443, 2019]}
        amend(RUNTIME_KIND, change=run, container=proxy)
    amend(RUNTIME_KIND, change=_on_loopback, host=MACHINE)
    amend(NETWORK_KIND, change=lambda held: {**held, "containers": [*({*held["containers"]} - {docker.FRONT_DOOR})]})
    _routes()
    _records()
    infra.observe(ManagedResource.objects.filter(key__in=[f"{name}-container" for name in ADDED]))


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


def _on_loopback(record):
    bound = [{**each, "host_ip": LOOPBACK} for each in record.get("port_bindings", ())]
    return {**record, "port_bindings": bound}


def _routes():
    """Each name's route, to loopback on the machine whose Caddy holds it."""

    for hostname, _container, port, _image in SERVICES:
        amend("caddy.route", change={"upstream": f"{LOOPBACK}:{port}"}, domain=hostname)
    amend("caddy.route", change={"upstream": f"{LOOPBACK}:{EDGE_PORT}"}, domain=EDGE_NAME)
    added = {
        TWIN_NAME: (SSH, EDGE_PORT),
        DOWN_NAME: (SSH, DOWN_PORT),
        GATE_NAME: (SSH, GATE_PORT),
        ANSWERED_NAME: (EDGE, None),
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
    infra.observe([network.declare_rewrite(FORMER_PROXY, network.rewrite(FORMER_NAME))])
    own = {"name": GATE_NAME, "domains": [GATE_NAME]}
    amend("caddy.route", change=lambda held: {**held, "certificate": held["certificate"] | own}, domain=GATE_NAME)
    amend(
        "adguard.rewrite",
        network.rewrite(FORMER_NAME),
        *(
            {"connection_ref": ADGUARD, "domain": hostname, "answer": LAN if ref == SSH else tailnet_v4(EDGE)}
            for hostname, (ref, _port) in added.items()
        ),
    )


def _records():
    """The public records of the names answered outside the machines."""

    for key, fields in (
        ("site", (ZONE, "AAAA", DISCARD, None, True)),
        ("demo", (PAGES_NAME, "CNAME", f"{GITHUB_LOGIN}.{PAGES_HOST}", None, False)),
    ):
        record = network.record(*fields)
        amend("cloudflare.dns_record", record)
        declared = ManagedResource.objects.create(
            key=f"{network.ZONE_KEY}-{key}",
            kind="cloudflare.dns_record",
            spec=record_spec("cloudflare.dns_record", DnsRecordRecord(**record)),
        )
        infra.observe([declared])
