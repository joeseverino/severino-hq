"""The showcase's names, addresses and the stable values derived from them."""

import hashlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from django.utils import timezone

from hq.platform.application import reach
from hq.platform.application.images import ImageRef

MACHINE = "docker-host-01"
# Made up, at the length a home LAN's addresses run to.
LAN = "10.100.200.214"
LAN_SUBNET = "10.100.200.0/24"
HQ = "hq.example.com"
ZONE = "example.com"
PROXY = "172.18.0.2"
# The tailnet's devices besides the machine, as their owner named them.
LAPTOP_NAME = "macbook-pro-16"
PHONE_NAME = "iphone-16-pro"
VIEWER_PHONE_NAME = "rileys-iphone"
TV_NAME = "apple-tv"
# A machine at the edge, an exit node whose Caddy serves the uptime page.
EDGE = "edge-01"
# The home's public address, from a documentation range.
PUBLIC = "198.51.100.7"
# The name people sign in to HQ at.
SIGN_IN = f"sso.{ZONE}"
# The person who runs it: their username in HQ, first and last name, and the
# address they sign in with.
OWNER_USERNAME = "joe"
OWNER_NAME = ("Joe", "Severino")
OWNER = f"{OWNER_USERNAME}@{ZONE}"
# A person of the household who may look, and the address their devices sign in with.
VIEWER_USERNAME = "riley"
VIEWER = f"{VIEWER_USERNAME}@{ZONE}"
SSO = "hq.platform.core.oidc.HQOIDCAuthenticationBackend"
# Their GitHub login, as it approves a deploy, reviews and commits; the
# repositories stay under the example account.
GITHUB_LOGIN = "joeseverino"

PORTAINER = "portainer"
CLOUDFLARE = "cloudflare"
ADGUARD = "adguard"
TAILSCALE = "tailscale"
# A shell connection is named for the machine it opens, which is what makes it
# that machine rather than a fifth one.
SSH = MACHINE
# The machine the controller runs on, beside HQ, and so the id it reports as,
# as production's falls back to its machine's hostname. It has a Caddy HQ
# manages too, as the edge machine does.
CONTROLLER = MACHINE
GITHUB = "github"
BACKUPS = "r2"
FORGEJO = "forgejo"


def hexed(*parts, length=64):
    """A stable hex string for ``parts``: the same build gives the same values."""

    return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()[:length]


def share(within: timedelta, *key) -> timedelta:
    """A stable part of ``within`` for ``key``: how the estate spreads a
    duration or a moment, so no two of its records fall alike."""

    return within * (int(hexed("share", *key), 16) % 1000) / 1000


def on(day: date, *key) -> datetime:
    """A moment on ``day`` during waking hours, the same in every build, never ahead of now."""

    minutes = 8 * 60 + int(hexed("at", day, *key), 16) % (13 * 60)
    at = timezone.make_aware(datetime.combine(day, time(minutes // 60, minutes % 60)))
    return min(at, timezone.now() - timedelta(minutes=1))


def days_back(days: int, *key) -> datetime:
    return on(timezone.localdate() - timedelta(days=days), *key)


def back(age: timedelta, *key) -> datetime:
    """``age`` ago: within the day it says, at a waking moment of its own
    once it is a day or more, so a record's time is never the build's."""

    return days_back(age.days, *key) if age.days else timezone.now() - age


# The ranges only Tailscale issues, as HQ declares them, and a MagicDNS domain
# in the form Tailscale assigns one, its label made up.
TAILNET_V4, TAILNET_V6 = reach.TAILNET
MAGIC_DNS = "tailc0ffee.ts.net"
# Each device's place in the tailnet. Its addresses are patterned, so plainly
# made up, and as long as real ones run.
DEVICES = {
    MACHINE: 103,
    LAPTOP_NAME: 104,
    PHONE_NAME: 105,
    EDGE: 106,
    VIEWER_PHONE_NAME: 107,
    TV_NAME: 108,
}


def node_id(device):
    """Its stable id, as Tailscale writes one."""

    return f"nExample{DEVICES[device]}CNTRL"


def tailnet_v4(device):
    """Its IPv4 address; ``None`` is the one address of the range no device holds."""

    return f"100.101.102.{DEVICES.get(device, 99)}"


def tailnet_v6(device):
    """Its IPv6 address, which every device has beside its IPv4 one."""

    return str(TAILNET_V6[0x1001_2002_3003_4004_5000 + DEVICES[device]])


def magic_dns(device):
    return f"{device}.{MAGIC_DNS}"


TAILNET = tailnet_v4(MACHINE)
TAILNET6 = tailnet_v6(MACHINE)
LAPTOP = tailnet_v4(LAPTOP_NAME)
PHONE = tailnet_v4(PHONE_NAME)


def container_id(name):
    """A stable, Docker-shaped short ID for a container."""

    return hexed(name)[:12]


def digest(*parts):
    return f"sha256:{hexed('digest', *parts)}"


# The commit HQ was built from and the digest of the image that carries it.
HQ_REVISION = hexed("hq", "revision", length=40)
HQ_DIGEST = digest("ghcr.io/example/hq", "2.4.0")
HQ_SOURCE = "https://github.com/example/hq"
# The commit HQ's image names: built on its pull request and promoted at merge,
# it names that head, which production's deployment never records.
HQ_PULL_HEAD = hexed("hq", "pull head", length=40)

# Hostname, container, port, image: what the proxy routes and where it lands.
SERVICES = (
    (HQ, "hq", 8000, f"ghcr.io/example/hq:2.4.0@{HQ_DIGEST}"),
    ("photos.example.com", "immich", 2283, "ghcr.io/immich-app/immich-server:v1.120.0"),
    ("streaming.example.com", "jellyfin", 8096, "jellyfin/jellyfin:10.10.0"),
    ("git.example.com", "forgejo", 3000, "codeberg.org/forgejo/forgejo:9.0.1"),
    ("home.example.com", "home-automation", 8123, "ghcr.io/homelab-builds/home-automation:2024.11.3"),
    (SIGN_IN, "pocket-id", 1411, "ghcr.io/pocket-id/pocket-id:v1.15.0"),
)
# What holds Docker's socket on the host, which Portainer reaches Docker through.
SOCKET_PROXY = "socket-proxy"
# Containers that run the estate rather than serve a name.
SUPPORT = (
    ("adguard", 3080, "adguard/adguardhome:v0.107.55"),
    ("caddy", 2019, "caddy:2.10.0"),
    ("portainer", 9443, "portainer/portainer-ce:2.24.0"),
    (SOCKET_PROXY, 2375, "tecnativa/docker-socket-proxy:0.3.0"),
    ("portainer-agent", 9001, "portainer/agent:2.24.0"),
    # Built on the host from the apps repository's Compose files, under a tag no registry holds.
    ("thumbnailer", 8086, "thumbnailer:local"),
)
# The one container whose image its host builds.
BUILT = "thumbnailer"
# The commit of the apps repository its machine last applied.
APPLY_REVISION = hexed("applied", "homelab", length=40)
# Every container: name, port, image.
CONTAINERS = (*((c, p, i) for _h, c, p, i in SERVICES), *SUPPORT)
# What the edge machine runs behind its proxy, and the proxy: name, ports, image.
EDGE_CONTAINER, EDGE_PORT = "uptime-kuma", 3001
EDGE_PROXY = "edge-caddy"
# The name its Caddy hands to it.
EDGE_NAME = f"uptime.{ZONE}"
# The one name of the home's own, and the port of the app behind it.
HOME_NAME, HOME_PORT = "homelab", 9443
# The repository on a git host of its own that keeps the edge machine's sites.
SERVERS, SERVERS_URL = "example/servers", f"https://git.{ZONE}/example/servers"
# The folder of each machine whose Caddy takes its sites from git: the edge
# machine's in that repository, the other's in the apps'. HQ's own site has a snippet made for it, and a name of the home's own its own certificate.
CADDY_FOLDERS: tuple[dict[str, Any], ...] = tuple(
    {
        "server": server,
        "files": {name: hexed(name, server, length=40) for name in ("caddyfile", "sites")},
        "snippets": ["app", "sso", *own],
        "certificates": {
            each: "/etc/caddy/certs/{args[0]}.pem" if each == "private_ca" else "/etc/caddy/certs/fullchain.pem"
            for each in ("app", "sso", *own)
        },
        "sites": [{"name": name, "snippet": by, "upstream": str(port), "note": ""} for by, name, port in served],
        "fault": None,
    }
    for server, own, served in (
        (
            MACHINE,
            ("private_ca", "hq"),
            [
                *(("hq" if name == HQ else "app", name, port) for name, _container, port, _image in SERVICES),
                ("private_ca", HOME_NAME, HOME_PORT),
            ],
        ),
        (EDGE, (), [("app", EDGE_NAME, EDGE_PORT)]),
    )
)


def _way(
    name: str, leads: str, source: str, target: str, *ports: int, udp: bool = False, fixed: bool = False, why: str
):
    """One path of a server's firewall, its ends by the names its list gives them."""

    apps = {container for container, _port, _image in CONTAINERS}
    ends = ({"name": each, "said": _CALLED.get(each, ""), "app": each in apps} for each in (source, target))
    return {
        "name": name,
        "leads": leads,
        "source": next(ends),
        "target": next(ends),
        "ports": [*ports],
        "protocols": ["tcp", "udp"] if udp else ["tcp"] if ports else [],
        "reason": why,
        "fixed": fixed,
    }


# What the list's own names stand for.
_CALLED = {
    "tailnet": "anyone on the tailnet",
    "house": "the house's network",
    "edge": EDGE,
    "internet": "the internet",
    "trap": "a trap for scanners",
    "hq-web": "Severino HQ",
    "name-server": "the public name server",
}
# The machine's firewall as its list says it: each way a path leads, to one
# port, several or any, those HQ needs, and names that stand for nothing HQ knows.
FIREWALL: dict[str, Any] = {
    "server": MACHINE,
    "fault": "",
    "files": [
        {"path": path, "object": hexed(path, length=40)}
        for path in ("firewall/names.yml", *(f"firewall/{MACHINE}/{name}.yml" for name in ("apps", "names", "paths")))
    ],
    "paths": [
        _way("web", "in", "tailnet", "caddy", 80, 443, fixed=True, why="People open the sites from their own devices."),
        _way(
            "dns-away", "in", "tailnet", "adguard", 53, udp=True, fixed=True, why="Names are answered away from home."
        ),
        _way("dns-house", "in", "house", "adguard", 53, udp=True, why="Names are answered in the house."),
        _way("scanners", "in", "house", "trap", 23, 445, why="Whoever tries these is looking around."),
        _way("photos-answer", "in", "edge", "immich", 2283, why="The edge machine asks whether the photos answer."),
        _way("nightly-copy", "in", "nas", "copy-intake", 8022, why="The storage box fetches the nightly copy."),
        _way("photos", "between", "caddy", "immich", 2283, why="The photos are a site of their own."),
        _way("hq", "between", "caddy", "hq-web", 8000, fixed=True, why="HQ is a site here."),
        _way("hq-docker", "between", "hq-web", "portainer", 9443, fixed=True, why="HQ asks Portainer what runs."),
        _way("photo-maps", "out", "immich", "internet", 443, why="A photo's place is drawn on a map."),
        _way("spare-dns", "out", "adguard", "name-server", 53, udp=True, why="AdGuard asks it for public names."),
        _way("travel", "out", "tailnet", "internet", why="A laptop on hotel Wi-Fi goes online from here."),
    ],
}


def _names() -> list[dict[str, Any]]:
    """What the list gives a name to: what its paths lead between, each app by
    its port, and one that only asks. Only what comes from elsewhere is never opened."""

    ports = {container: port for container, port, _image in CONTAINERS}
    ends = {end["name"]: end for path in FIREWALL["paths"] for end in (path["source"], path["target"])}
    ends["apps"] = {"name": "apps", "said": "every app", "app": False}
    asks = {"tailnet", "house", "edge", "nas", "hq-web", "apps"}
    return [
        {
            **end,
            "asks": end["app"] or name in asks,
            "opens": name not in ("tailnet", "apps"),
            "ports": [ports[name]] if name in ports else [8000] if name == "hq-web" else [],
        }
        for name, end in sorted(ends.items())
    ]


FIREWALL["names"] = _names()
EDGE_CONTAINERS = (
    (EDGE_CONTAINER, (EDGE_PORT,), "louislam/uptime-kuma:1.23.16"),
    (EDGE_PROXY, (80, 443), "caddy:2.8.4"),
)
# Where each image's source lives, as its build labels say.
SOURCES = {
    "hq": HQ_SOURCE,
    "immich": "https://github.com/immich-app/immich",
    "jellyfin": "https://github.com/jellyfin/jellyfin",
    "home-automation": "https://github.com/homelab-builds/home-automation",
    "forgejo": "https://github.com/forgejo/forgejo",
    "adguard": "https://github.com/AdguardTeam/AdGuardHome",
    "caddy": "https://github.com/caddyserver/caddy",
    "portainer": "https://github.com/portainer/portainer",
    SOCKET_PROXY: "https://github.com/Tecnativa/docker-socket-proxy",
    "portainer-agent": "https://github.com/portainer/agent",
    "pocket-id": "https://github.com/pocket-id/pocket-id",
    EDGE_CONTAINER: "https://github.com/example/uptime",
    EDGE_PROXY: "https://github.com/caddyserver/caddy",
}


# The release published since the version that runs, which waits for Renovate to open its update.
NEWER = {"jellyfin": "10.10.1"}
# The same in the sets with an update open (``work.update_opened``): home-automation's too.
OPENED = {**NEWER, "home-automation": "2024.12.1"}
# The container whose publisher keeps its source private and attaches no
# package list to its image, so nothing can be checked against it.
UNCHECKABLE = EDGE_CONTAINER
# A release out of an app whose repository's Renovate rules cap it below, as
# an agent is held to its server's version: Renovate offers it nothing, so it
# is no update.
CAPPED = {"portainer-agent": "3.0.0"}


def now():
    return timezone.now()


def stamp(age=timedelta(0)):
    """An instant ``age`` ago in UTC, as systemd and the registries write one."""

    return (timezone.now() - age).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(age=timedelta(0)):
    return (timezone.now() - age).isoformat()


# The login HQ's dependency update run opens its pull requests as.
UPDATER = "severino-hq[bot]"


def image_ref(image: str) -> ImageRef:
    """An image the estate declares, read as HQ reads one; it writes none HQ cannot read."""

    if (ref := ImageRef.parse(image)) is None:
        raise ValueError(f"{image!r} is no image reference.")
    return ref
