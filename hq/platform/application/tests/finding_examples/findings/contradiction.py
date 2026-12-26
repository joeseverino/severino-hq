from collections.abc import Callable

from hq.platform.core.testing import declare

from ....findings.steps import Do
from ....tone import Tone
from ...service_world import declare_world, healthy
from ...test_app_updates import UPDATER
from ...test_paths import CLOUDFLARE, PUBLIC_RANGE, declare_certificate, estate, record, store
from .. import Example, Examples, Raised, Says, managed, on, otherwise

APP, SHOP = (
    {"host": "lab-1", "name": "app", "ports": [8000], "state": "running"},
    {"host": "edge-1", "name": "shop", "ports": [8080], "state": "running"},
)
STRAY = {**SHOP, "name": "stray", "ports": [9000]}
OLD = (record("shop.example.com", "A", "198.51.100.20"), record("old.example.com", "A", "198.51.100.20", proxied=False))
DB = record("db.example.com", "A", "198.51.100.20", proxied=False)
DB_REWRITE = {"domain": "db.example.com", "answer": "100.64.0.10", "connection_ref": "example-adguard"}
APP_REWRITE = {"domain": "app.example.com", "answer": "100.64.0.10", "connection_ref": "example-adguard"}
SPLIT = {"cloudflare.dns_record": (OLD[0], DB), "adguard.rewrite": (APP_REWRITE, DB_REWRITE)}
CHANGE = "infrastructure.resource.update"
WATCHED = {"connection_ref": "example-portainer"}
UNPUBLISHED = "app.example.com: Forwards to an unpublished port on lab-1"
UNPUBLISHED_ROUTE = {"domain_names": ["app.example.com"], "forward_host": "100.64.0.10", "forward_port": 8099}
# Said with its name away from the name's own page.
STOPPED_HERE = "Leads to shop on edge-1, which is stopped"
STOPPED = (f"shop.example.com: {STOPPED_HERE}", STOPPED_HERE)
SPLIT_HERE = "Goes to edge-1 from the internet and lab-1 from home"
SPLIT_SAID = f"db.example.com: {SPLIT_HERE}"


def gate(name: str, domain: str, kind: str = "self_hosted") -> dict:
    return {
        "connection_ref": CLOUDFLARE,
        "account_id": "0123abcd",
        "id": "a1",
        "name": name,
        "domain": domain,
        "type": kind,
    }


def open_on(*ports: int) -> dict:
    """The edge's public address, answering the internet on ``ports``."""

    return {
        "record": "perimeter",
        "connection_ref": "example-ssh",
        "public_addresses": ["198.51.100.20"],
        "ports_checked": list(ports),
        "answered_publicly": list(ports),
    }


def an_edge() -> object:
    """The edge alone, an install that has no proxy and no DNS for HQ to read."""

    declare("edge-1", "machine", {"name": "edge-1", "addresses": ["198.51.100.20"]})
    return PUBLIC_RANGE


def on_estate(read: dict, *declared: tuple[str, str, dict], raises: tuple[Says, ...] = ()) -> Example:
    """``test_paths.estate``, with ``read`` stored over its readings and ``declared`` held as (key, kind, spec)."""

    def given():
        estate()
        for kind, records in read.items():
            store(kind, *records)
        for key, kind, spec in declared:
            declare(key, kind, spec)
        return PUBLIC_RANGE

    return Example(given=given, raises=raises)


def declared(*rows: Callable[[], object], raises: tuple[str, ...] = ()) -> Example:
    return Example(given=lambda: [row() for row in rows], raises=raises)


def rewrite(key: str, domain: str, answer: str) -> Callable[[], object]:
    """An internal answer HQ declares, read healthy."""

    return lambda: healthy(declare(key, "adguard.rewrite", {"domain": domain, "answer": answer}))


CONSISTENT = on_estate({})

EXAMPLES = (
    Examples(
        "served-certificate-not-held",
        fires=(
            Example(
                given=lambda: (managed("tls.certificate"), declare_certificate(matches=False)),
                raises=(
                    Raised(
                        on("example", "app.example.com serves another certificate"),
                        presses=("infrastructure.resource.reconcile",),
                        steps=(),
                    ),
                ),
            ),
            # Its press refused, with no connection that manages it: what to do instead.
            Example(
                given=lambda: declare_certificate(matches=False),
                raises=(
                    Raised(
                        on("example", "app.example.com serves another certificate"),
                        presses=("infrastructure.resource.reconcile",),
                        steps=otherwise("served-certificate-not-held"),
                    ),
                ),
            ),
        ),
        quiet=(Example(given=lambda: declare_certificate(matches=True)),),
    ),
    Examples(
        "public-name-served-by-nothing",
        fires=(on_estate({"cloudflare.dns_record": OLD}, raises=("old.example.com: Leads nowhere",)),),
        quiet=(
            CONSISTENT,
            # A machine HQ reads no containers on is unknown, not unserved.
            on_estate({"cloudflare.dns_record": OLD, "portainer.container": (APP,)}),
            # A proxy on its machine's own network serves the names that reach the machine.
            on_estate(
                {
                    "cloudflare.dns_record": OLD,
                    "portainer.container": (
                        APP,
                        {"host": "edge-1", "name": "proxy", "ports": [], "network_mode": "host", "state": "running"},
                    ),
                    "portainer.runtime": (
                        {
                            "host": "edge-1",
                            "container": "proxy",
                            "network_mode": "host",
                            "exposed_ports": [80, 443],
                            "connection_ref": "example-portainer",
                        },
                    ),
                }
            ),
        ),
    ),
    Examples(
        "route-to-stopped-container",
        fires=(
            on_estate(
                {"portainer.container": (APP, {**SHOP, "state": "exited"})},
                raises=(
                    Raised(
                        STOPPED,
                        presses=("infrastructure.resource.adopt",),
                        steps=(Do("Adopt shop, then start it.", label="Start container"),),
                    ),
                ),
            ),
            # One HQ watches is started.
            on_estate(
                {"portainer.container": (APP, {**SHOP, "state": "exited"})},
                ("edge-1-shop", "portainer.container", {**WATCHED, "host": "edge-1", "name": "shop"}),
                raises=(Raised(STOPPED, presses=("infrastructure.resource.start",)),),
            ),
            on_estate(
                {"npm.proxy_host": ({**UNPUBLISHED_ROUTE, "forward_scheme": "http", "connection_ref": "example-npm"},)},
                raises=(Raised(UNPUBLISHED, severity=Tone.ATTENTION),),
            ),
            # A declaration of the port, for a container the reading no longer lists.
            on_estate(
                {"npm.proxy_host": ({**UNPUBLISHED_ROUTE, "forward_scheme": "http", "connection_ref": "example-npm"},)},
                (
                    "lab-1-report",
                    "portainer.container",
                    {**WATCHED, "host": "lab-1", "name": "report", "serves_ports": [8099]},
                ),
                raises=(Raised(UNPUBLISHED, severity=Tone.ATTENTION),),
            ),
        ),
        quiet=(CONSISTENT,),
    ),
    Examples(
        "gate-guards-nothing",
        fires=(
            on_estate(
                {"cloudflare.access_app": (gate("Old admin", "gone.example.com"),)},
                raises=(
                    Raised(
                        on("gone.example.com"),
                        presses=("infrastructure.access_name.remove",),
                    ),
                ),
            ),
        ),
        # One on a domain HQ does not read names nothing it could see, and a
        # wildcard record answers for every name below it.
        quiet=(
            CONSISTENT,
            on_estate({"cloudflare.access_app": (gate("Login", "team.provider.example/warp", "warp"),)}),
            on_estate(
                {
                    "cloudflare.access_app": (gate("Old admin", "gone.example.com"),),
                    "cloudflare.dns_record": (record("*.example.com", "A", "198.51.100.20"),),
                }
            ),
        ),
    ),
    Examples(
        "split-horizon-disagrees",
        fires=(
            on_estate(SPLIT, raises=(SPLIT_SAID,)),
            # Each record HQ declares is offered its change.
            on_estate(
                SPLIT,
                ("example-db-rewrite", "adguard.rewrite", DB_REWRITE),
                raises=(Raised((SPLIT_SAID, SPLIT_HERE), presses=(CHANGE,)),),
            ),
            on_estate(
                SPLIT,
                ("example-db-rewrite", "adguard.rewrite", DB_REWRITE),
                ("example-db-record", "cloudflare.dns_record", DB),
                raises=(Raised((SPLIT_SAID, SPLIT_HERE), presses=(CHANGE, CHANGE)),),
            ),
        ),
        quiet=(
            CONSISTENT,
            # A proxy that carries both answers to one machine agrees.
            on_estate({"cloudflare.dns_record": (OLD[0], {**OLD[1], "name": "app.example.com"})}),
            # So does an edge that proxies on to the internal machine.
            on_estate(
                {
                    "caddy.route": (
                        {
                            "connection_ref": "example-edge",
                            "domain": "shop.example.com",
                            "upstream": "100.64.0.10:8000",
                        },
                    ),
                    "adguard.rewrite": (APP_REWRITE, {**APP_REWRITE, "domain": "shop.example.com"}),
                }
            ),
        ),
    ),
    Examples(
        "published-port-unfronted",
        fires=(
            # shop answers too, but a route leads to it.
            on_estate(
                {
                    "portainer.container": (APP, SHOP, STRAY),
                    "host.perimeter": (open_on(8080, 9000),),
                },
                raises=(Raised("stray: Open to the internet on port 9000", severity=Tone.SERIOUS),),
            ),
            # No proxy and no DNS to read, only the edge, which serves no
            # route: the port answers all the same.
            Example(
                readings={
                    "portainer.container": (STRAY,),
                    "host.perimeter": (open_on(9000),),
                    "caddy.route": (),
                },
                given=an_edge,
                raises=(Raised("stray: Open to the internet on port 9000", severity=Tone.SERIOUS),),
            ),
            # One whose compose file a repository holds has its port bound there by HQ.
            Example(
                readings={
                    "portainer.container": ({**STRAY, "stack": "stray"},),
                    "portainer.runtime": (
                        {
                            **WATCHED,
                            "host": "edge-1",
                            "container": "stray",
                            "service": "stray",
                            "port_bindings": [{"container_port": "80/tcp", "host_ip": "", "host_port": "9000"}],
                        },
                    ),
                    "portainer.compose_project": (
                        {"host": "edge-1", "name": "stray", "config_files": ["/srv/apps/stray/compose.yaml"]},
                    ),
                    "github.repository": (
                        {
                            "connection_ref": "github",
                            "repository": "example/alpha",
                            "url": "https://github.com/example/alpha",
                            "default_branch": "main",
                            "compose": ["compose/stray/compose.yaml"],
                            "updater": UPDATER,
                        },
                    ),
                    "host.perimeter": (open_on(9000),),
                    "caddy.route": (),
                },
                given=an_edge,
                raises=(
                    Raised(
                        "stray: Open to the internet on port 9000",
                        severity=Tone.SERIOUS,
                        presses=("container.hardening.apply",),
                        steps=(
                            Do(
                                "If it is meant to be public, put a proxy route in front of it.",
                                label="Add proxy route",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        # The proxy every route enters through is what is in front.
        quiet=(
            CONSISTENT,
            on_estate(
                {
                    "portainer.container": (APP, SHOP, {**SHOP, "name": "caddy", "ports": [80, 443]}),
                    "host.perimeter": (open_on(80, 443),),
                }
            ),
        ),
    ),
    Examples(
        "service-wiring-incomplete",
        # Two declarations of one kind contradict each other.
        fires=(
            declared(
                lambda: declare_world(containers=True),
                rewrite("dns-a", "app.example.com", "10.0.0.10"),
                rewrite("dns-b", "app.example.com", "10.0.0.10"),
                raises=(on("app.example.com", "Two internal DNS records are set up for this name"),),
            ),
        ),
        # An internal rewrite per address family does not compete.
        quiet=(
            declared(
                lambda: declare_world(containers=True),
                rewrite("dns-a", "app.example.com", "10.0.0.10"),
                rewrite("dns-b", "app.example.com", "fd00::10"),
            ),
        ),
    ),
)
