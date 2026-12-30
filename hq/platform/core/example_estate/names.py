"""The showcase's names, addresses and the stable values derived from them."""

import hashlib
import re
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
# Their GitHub login, which owns the repositories too.
GITHUB_LOGIN = "example"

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


# How long ago HQ's repository was last pushed to, and the draft open in the photo library's.
PUSHED, DRAFTED = timedelta(minutes=4), timedelta(hours=3)


def since(clock: str, unit: str) -> timedelta:
    """How long ago ``unit`` last started, a timer setting it off at ``clock``
    ("03:15") each day and letting it wait part of half an hour."""

    hour, minute = map(int, clock.split(":"))
    at = timezone.localtime().replace(hour=hour, minute=minute, second=0, microsecond=0)
    return (timezone.now() - at - share(timedelta(minutes=30), unit)) % timedelta(days=1)


def backed_up() -> timedelta:
    """How long ago HQ last backed itself up, as its timer sets it off."""

    return since("03:15", "severino-hq-backup.timer")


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

# The newest release of each product the estate runs, as its registry tags the
# image or the program reports itself: the one place a version is written.
# Docker's socket proxy stands at the newest its registry holds, a release
# behind the newest its project tagged.
VERSIONS = {
    "immich": "v4.0.1",
    "jellyfin": "12.3",
    "forgejo": "17.0.5",
    "pocket-id": "v3.5.0",
    "adguard": "v1.0.3",
    "caddy": "2.11.9",
    "portainer": "2.45.6",
    "socket-proxy": "v0.5.0",
    "uptime-kuma": "2.5.13",
    "grafana": "13.4.1",
    "linkding": "1.47.0",
    "oauth2-proxy": "v7.15.6",
    "nginx-proxy-manager": "2.17.1",
    "tailscale": "1.106.7",
    "docker": "29.10.2",
}
# The release published since the version that runs, which waits for Renovate to open its update.
NEWER = {"jellyfin": "12.4"}
# The products whose releases GitHub tags with a "v" their images leave out.
_TAGGED_V = ("caddy", "jellyfin", "edge-caddy")


def after(tag: str) -> str:
    """The patch after ``tag``, made up: the newest release has none yet."""

    return re.sub(r"\d+$", lambda last: str(int(last[0]) + 1), tag)


def major_after(tag: str) -> str:
    """The major version after ``tag``'s, made up as ``after``'s is."""

    first, *rest = re.findall(r"\d+", tag)
    return f"{'v' * tag.startswith('v')}{int(first) + 1}{'.0' * len(rest)}"


def release_tag(name: str, tag: str) -> str:
    """The tag of ``name``'s release on GitHub that its image's ``tag`` is built from."""

    return f"v{tag}" if name in _TAGGED_V else tag


def _weekly(days: int) -> tuple[str, datetime]:
    """The home automation image released ``days`` ago: named by its year,
    month and week, as a calendar version is, and when."""

    at = days_back(days, "home-automation", days)
    day = timezone.localtime(at).date()
    return f"{day.year}.{day.month}.{(day.day - 1) // 7}", at


# Its last four releases, each in a week of its own: the one that runs first.
_WEEKLY = dict(_weekly(days) for days in (26, 19, 12, 5))
HOME_RUNS, HOME_STALE, HOME_OPENED, HOME_NEWEST = _WEEKLY


def published(name: str, tag: str) -> datetime:
    """When ``name``'s release ``tag`` came out: what runs weeks before its
    container started, and what came after it since."""

    if tag in _WEEKLY:
        return _WEEKLY[tag]
    if tag == VERSIONS.get(name, tag):
        return back(timedelta(days=16) + share(timedelta(days=30), name), name)
    return back(timedelta(days=11 if tag == after(VERSIONS[name]) and tag not in NEWER.values() else 4), name, tag)


# Hostname, container, port, image: what the proxy routes and where it lands.
SERVICES = (
    (HQ, "hq", 8000, f"ghcr.io/example/hq:2.4.0@{HQ_DIGEST}"),
    ("photos.example.com", "immich", 2283, f"ghcr.io/immich-app/immich-server:{VERSIONS['immich']}"),
    ("streaming.example.com", "jellyfin", 8096, f"jellyfin/jellyfin:{VERSIONS['jellyfin']}"),
    ("git.example.com", "forgejo", 3000, f"codeberg.org/forgejo/forgejo:{VERSIONS['forgejo']}"),
    ("home.example.com", "home-automation", 8123, f"ghcr.io/homelab-builds/home-automation:{HOME_RUNS}"),
    (SIGN_IN, "pocket-id", 1411, f"ghcr.io/pocket-id/pocket-id:{VERSIONS['pocket-id']}"),
)
# What holds Docker's socket on the host, which Portainer reaches Docker through.
SOCKET_PROXY = "socket-proxy"
# Containers that run the estate rather than serve a name.
SUPPORT = (
    ("adguard", 3080, f"adguard/adguardhome:{VERSIONS['adguard']}"),
    ("caddy", 2019, f"caddy:{VERSIONS['caddy']}"),
    ("portainer", 9443, f"portainer/portainer-ce:{VERSIONS['portainer']}"),
    (SOCKET_PROXY, 2375, f"tecnativa/docker-socket-proxy:{VERSIONS['socket-proxy']}"),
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
# What Portainer reads the edge machine's Docker through.
EDGE_AGENT = "portainer-agent"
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
    "lan": "the LAN",
    "nas": "the NAS",
    "backup-sftp": "the backup SFTP server",
    "edge": EDGE,
    "internet": "the internet",
    "honeypot": "the honeypot",
    "hq-web": "Severino HQ",
    "quad9": "Quad9",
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
        _way("web", "in", "tailnet", "caddy", 80, 443, fixed=True, why="HTTPS to published sites."),
        _way("dns-tailnet", "in", "tailnet", "adguard", 53, udp=True, fixed=True, why="DNS for tailnet devices."),
        _way("dns-lan", "in", "lan", "adguard", 53, udp=True, why="DNS for the LAN."),
        _way("honeypot", "in", "lan", "honeypot", 23, 445, why="Honeypot."),
        _way("uptime-immich", "in", "edge", "immich", 2283, why="Uptime Kuma health check."),
        _way("nas-backup", "in", "nas", "backup-sftp", 8022, why="Nightly backup."),
        *(
            _way(app, "between", "caddy", app, port, why=f"Reverse proxy for {name}.")
            for name, app, port, _image in SERVICES
            if name != HQ
        ),
        _way(HOME_NAME, "between", "caddy", "portainer", HOME_PORT, why=f"Reverse proxy for {HOME_NAME}."),
        _way("hq", "between", "caddy", "hq-web", 8000, fixed=True, why=f"Reverse proxy for {HQ}."),
        _way("hq-docker", "between", "hq-web", "portainer", 9443, fixed=True, why="HQ reads Portainer."),
        _way("immich-updates", "out", "immich", "internet", 443, why="Release checks."),
        _way("dns-bootstrap", "out", "adguard", "quad9", 53, udp=True, why="Bootstrap DNS."),
        _way("subnet-route", "out", "tailnet", "lan", why="Subnet router."),
    ],
}


def _names() -> list[dict[str, Any]]:
    """What the list gives a name to: what its paths lead between, each app by
    its port, and one that only asks. Only what comes from elsewhere is never opened."""

    ports = {**{container: [port] for container, port, _image in CONTAINERS}, "caddy": [80, 443], "hq-web": [8000]}
    ends = {end["name"]: end for path in FIREWALL["paths"] for end in (path["source"], path["target"])}
    ends["apps"] = {"name": "apps", "said": "every app", "app": False}
    asks = {"tailnet", "lan", "edge", "nas", "hq-web", "apps"}
    return [
        {
            **end,
            "asks": end["app"] or name in asks,
            "opens": name not in ("tailnet", "apps"),
            "ports": ports.get(name, []),
        }
        for name, end in sorted(ends.items())
    ]


FIREWALL["names"] = _names()


def _input(name: str, description: str, kind: str = "string", default: str = "", *options: str) -> dict[str, Any]:
    said = {"name": name, "description": description, "type": kind, "required": kind == "string"}
    return {**said, "default": default, "options": [*options]}


_FOLDER = "Its folder's name: lowercase letters, numbers and dashes."
# The forms the repository of the apps offers, as its workflow files declare them.
FORMS = [
    {
        "form": "new-app",
        "name": "New app",
        "inputs": [
            _input("name", _FOLDER),
            _input("image", "Where the image is published, with its tag."),
            _input("port", "The port it listens on.", "number", "8080"),
            _input("size", "How much memory it may use.", "choice", "small", "small", "medium", "large"),
            _input("public", "Anyone on the internet may open it.", "boolean", "false"),
        ],
    },
    {"form": "remove-app", "name": "Remove app", "inputs": [_input("name", _FOLDER)]},
]
EDGE_CONTAINERS = (
    (EDGE_CONTAINER, (EDGE_PORT,), f"louislam/uptime-kuma:{VERSIONS['uptime-kuma']}"),
    (EDGE_PROXY, (80, 443), f"caddy:{VERSIONS['caddy']}"),
    (EDGE_AGENT, (9001,), f"portainer/agent:{VERSIONS['portainer']}"),
)
# Where each image's source lives, as its build labels say.
SOURCES = {
    "hq": HQ_SOURCE,
    "immich": "https://github.com/immich-app/immich",
    "jellyfin": "https://github.com/jellyfin/jellyfin",
    "home-automation": "https://github.com/homelab-builds/home-automation",
    "forgejo": "https://codeberg.org/forgejo/forgejo",
    "adguard": "https://github.com/AdguardTeam/AdGuardHome",
    "caddy": "https://github.com/caddyserver/caddy",
    "portainer": "https://github.com/portainer/portainer",
    SOCKET_PROXY: "https://github.com/Tecnativa/docker-socket-proxy",
    "pocket-id": "https://github.com/pocket-id/pocket-id",
    EDGE_CONTAINER: "https://github.com/louislam/uptime-kuma",
    EDGE_AGENT: "https://github.com/portainer/portainer",
    EDGE_PROXY: "https://github.com/caddyserver/caddy",
}


# The same in the sets with an update open (``work.update_opened``): home-automation's too.
OPENED = {**NEWER, "home-automation": HOME_OPENED}
# A release out of an app whose repository's Renovate rules hold it to its
# major version: Renovate offers it nothing, so it is no update.
CAPPED = {"pocket-id": major_after(VERSIONS["pocket-id"])}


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
