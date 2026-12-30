"""The containers on the host: what Portainer reads of them, and what the
public registries say about the images they run."""

from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.observations import portainer
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.observations.public_registry import (
    DIGEST_KIND,
    IMAGE_KIND,
    UPSTREAM_KIND,
    VULNERABILITY_KIND,
)

from . import rehearsals
from .names import (
    BUILT,
    CAPPED,
    CONTAINERS,
    EDGE,
    EDGE_AGENT,
    EDGE_CONTAINER,
    EDGE_CONTAINERS,
    HOME_NEWEST,
    HQ_PULL_HEAD,
    HQ_SOURCE,
    LAN,
    MACHINE,
    NEWER,
    OPENED,
    PORTAINER,
    SOCKET_PROXY,
    SOURCES,
    VERSIONS,
    after,
    container_id,
    digest,
    hexed,
    image_ref,
    iso,
    major_after,
    now,
    published,
    release_tag,
    stamp,
    tailnet_v4,
)
from .sweep import amend, store

UP_FOR = timedelta(days=12)
# How a well-run container is run: a user, no-new-privileges, a limit, a check.
KEPT = {
    "user": "1000:1000",
    "security_opt": ["no-new-privileges:true"],
    "cap_drop": ["ALL"],
    "memory_limit": 1_073_741_824,
    "pids_limit": 512,
    "healthcheck": True,
    "health": "healthy",
    "restart_policy": "unless-stopped",
    "restart_count": 0,
    "network_mode": "bridge",
}
# The base each image is built from, as its Dockerfile names it, and the
# packages of it an SBOM lists, named the way OSV reads them.
_ALPINE = (
    "alpine@3.24",
    tuple(
        f"pkg:apk/alpine/{package}?distro=alpine-3.24.4"
        for package in (
            "alpine-baselayout@3.7.2-r1",
            "alpine-keys@2.6-r0",
            "apk-tools@3.0.15-r0",
            "busybox@1.37.0-r35",
            "ca-certificates-bundle@20261020-r0",
            "libcrypto3@3.5.10-r0",
            "libssl3@3.5.10-r0",
            "musl@1.2.6-r5",
            "musl-utils@1.2.6-r5",
            "ssl_client@1.37.0-r35",
            "zlib@1.4-r0",
        )
    ),
)
_DEBIAN_PACKAGES = tuple(
    f"pkg:deb/debian/{package}?distro=debian-13"
    for package in (
        "base-files@13.8+deb13u8",
        "bash@5.2.37-2",
        "coreutils@9.7-3",
        "dash@0.5.12-12",
        "grep@3.11-4",
        "gzip@1.13-1+deb13u1",
        "netbase@6.5",
        "sed@4.9-2+deb13u1",
        "tar@1.35+dfsg-3.1",
        "tzdata@2026f-0+deb13u1",
    )
)
_DEBIAN = ("debian@trixie-slim", _DEBIAN_PACKAGES)
_DISTROLESS = (
    "gcr.io/distroless/static-debian13@nonroot",
    tuple(each for each in _DEBIAN_PACKAGES if each.split("@")[0].endswith(("base-files", "netbase", "tzdata"))),
)
_BASES = {
    "hq": ("python@3.15-slim-trixie", _DEBIAN_PACKAGES),
    "immich": ("node@26.15.1-trixie-slim", _DEBIAN_PACKAGES),
    "jellyfin": _DEBIAN,
    "pocket-id": _DISTROLESS,
    SOCKET_PROXY: ("haproxy@3.4.2-alpine", _ALPINE[1]),
    **dict.fromkeys(("portainer", EDGE_AGENT), ("portainer/base@latest", _ALPINE[1])),
    EDGE_CONTAINER: ("louislam/uptime-kuma@base2", _DEBIAN_PACKAGES),
}
# What each container holds in memory, in megabytes, and what its image
# takes on disk; HQ's is what its releases measure (``rehearsals``).
_HOLDS = {
    "hq": (rehearsals.RUNNING.memory_mb, 410),
    "immich": (620, 1_940),
    "jellyfin": (410, 1_520),
    "forgejo": (180, 230),
    "home-automation": (390, 1_310),
    "pocket-id": (40, 90),
    "adguard": (160, 85),
    "caddy": (45, 65),
    "portainer": (60, 170),
    SOCKET_PROXY: (15, 45),
    BUILT: (120, 140),
}
MEMORY_USED = sum(memory for memory, _image in _HOLDS.values()) * 1_048_576
# Where each keeps what it stores, as its image or its Compose file mounts it.
# Jellyfin's image declares its cache too, which its Compose file leaves unnamed.
_KEEPS = {
    "immich": ("/data",),
    "jellyfin": ("/config",),
    "forgejo": ("/data",),
    "home-automation": ("/config",),
    "pocket-id": ("/app/data",),
    "adguard": ("/opt/adguardhome/work", "/opt/adguardhome/conf"),
    "caddy": ("/data", "/config"),
    SOCKET_PROXY: (),
}
UNNAMED_IN = "jellyfin"
# The image built on a distroless base, with no shell to run a check in (``shell_free``).
SHELL_FREE = SOCKET_PROXY
# The DNS server tailnet devices use, on the host's network its job needs and
# as root, which binding port 53 there under no-new-privileges takes, keeping
# more capabilities than NET_BIND_SERVICE.
HOST_NETWORK = "adguard"
HOST_NETWORK_PORT = next(port for name, port, _image in CONTAINERS if name == HOST_NETWORK)
DNS_PORT = 53
# The reverse proxy's ports, which the proxy publishes and AdGuard's image
# exposes too, though only one process can hold each.
FRONT_DOOR, FRONT_DOOR_PORTS = "caddy", (80, 443)
# Answered inside its own network alone, as its project asks: Docker's API
# behind the socket's proxy, and Caddy's admin address.
UNPUBLISHED = (SOCKET_PROXY, FRONT_DOOR)


def _published(name, port):
    if name == HOST_NETWORK:
        return []
    return [*(FRONT_DOOR_PORTS if name == FRONT_DOOR else ()), *([] if name in UNPUBLISHED else [port])]


def _up(name):
    """How long ``name``'s container has run: HQ's since its last deploy replaced it."""

    return rehearsals.ended(rehearsals.RUNNING) if name == "hq" else UP_FOR


def _up_for(age):
    """How Docker says a container started ``age`` ago: in hours for its first two days."""

    hours = int(age.total_seconds() // 3600)
    return f"Up {hours} hours" if hours < 48 else f"Up {age.days} days"


def containers():
    """Every container, running and healthy, with all Portainer reads of it."""

    store(CONTAINER_KIND, *(_running(name, port, image) for name, port, image in CONTAINERS))
    store(portainer.IMAGE_KIND, *(_pulled(name, image) for name, _port, image in CONTAINERS))
    store(portainer.RUNTIME_KIND, *(_runtime(name, port) for name, port, _image in CONTAINERS))
    store(portainer.VOLUME_KIND, *_volumes())
    store(portainer.STACK_KIND, *(stack(name) for name, _port, _image in CONTAINERS))
    store(portainer.NETWORK_KIND, *_networks())
    store(portainer.ENVIRONMENT_KIND, _environment())
    _registries()


def _environment(status="up", docker_version=VERSIONS["docker"], taken=timedelta(minutes=4)):
    """The host's Docker environment, as Portainer's snapshot ``taken`` ago says it."""

    return {
        "connection_ref": PORTAINER,
        "id": 1,
        "name": MACHINE,
        "host": MACHINE,
        "address": LAN,
        "local": True,
        "type": "docker",
        "status": status,
        "docker_version": docker_version,
        "snapshot_at": iso(taken),
    }


def edge_environment():
    """The edge machine's, read through the agent it runs."""

    return _environment() | {
        "id": 2,
        "name": EDGE,
        "host": EDGE,
        "address": tailnet_v4(EDGE),
        "local": False,
        "type": "agent",
        "agent_version": VERSIONS["portainer"],
    }


def on_machine(**fields):
    return {"connection_ref": PORTAINER, "environment_id": 1, "host": MACHINE, "host_address": LAN, **fields}


def _running(name, port, image):
    return {
        "id": container_id(name),
        "name": name,
        "stack": name,
        "host": MACHINE,
        "host_address": LAN,
        "connection_ref": PORTAINER,
        "image": started_by(name, image),
        "state": "running",
        "status": f"{_up_for(_up(name))} (healthy)",
        # Docker reports no published port on the host's network.
        "ports": _published(name, port),
        "network_mode": "host" if name == HOST_NETWORK else "bridge",
        "portainer_managed": False,
        **({"revision": HQ_PULL_HEAD, "source": HQ_SOURCE} if name == "hq" else {}),
    }


def pinned(image):
    """The image locked to the build that runs, as a well-kept compose file names it."""

    return image if image_ref(image).digest else f"{image}@{running_digest(image)}"


def started_by(name, image):
    """The reference a container was started by: pinned, but for the one its
    host builds, which no digest names."""

    return image if name == BUILT else pinned(image)


def running_digest(image):
    """The digest a container's image was pulled at: its own pin, or one derived from its tag."""

    ref = image_ref(image)
    return ref.digest or digest(ref.name, ref.tag)


def _pulled(name, image):
    ref = image_ref(image)
    # Docker keeps a build's tag as written, and its containerd store names
    # the build by a repository digest of its own, which no registry holds.
    built = name == BUILT
    return on_machine(
        id=digest("image-id", name),
        tags=[image if built else f"{ref.name}:{ref.tag}"],
        digests=[f"{ref.name}@{digest('image-id', name) if built else running_digest(image)}"],
        created_at=(
            now() - _up(name) - timedelta(hours=1) if name in ("hq", BUILT) else _built(name, ref.tag)
        ).isoformat(),
        size=_HOLDS[name][1] * 1_000_000,
        containers=[{"container": name, "reference": started_by(name, image), "service": name}],
    )


def _built(name, tag):
    """When the image of ``name``'s release ``tag`` was built: as it was published."""

    return published(name, tag) - timedelta(minutes=40)


def recreated(name, image):
    """``name``'s declared container recreated on ``image``, as Portainer lists it and the image it pulled."""

    (port,) = (port for each, port, _image in CONTAINERS if each == name)
    amend(CONTAINER_KIND, change=_running(name, port, image), name=name)
    amend(portainer.IMAGE_KIND, change=_pulled(name, image), id=digest("image-id", name))


def started(name, at):
    """``name``'s container started ``at``, after the rest of its machine."""

    amend(CONTAINER_KIND, change={"status": f"{_up_for(timezone.now() - at)} (healthy)"}, name=name)
    amend(portainer.RUNTIME_KIND, change={"started_at": at.isoformat()}, container=name)


# Docker's own socket, as what reads Docker mounts it.
SOCKET = {"type": "bind", "source": "/var/run/docker.sock", "destination": "/var/run/docker.sock", "read_only": True}
# The photo library's volume, which the thumbnailer reads beside it.
_PHOTOS = {"type": "volume", "source": "immich_data", "destination": "/photos", "read_only": True}


# The volume its image declares, which Docker named as nobody else did.
_UNNAMED = {
    "type": "volume",
    "source": hexed("volume", UNNAMED_IN),
    "destination": "/cache",
    "read_only": False,
}


def _volumes_of(name):
    """The volumes ``name``'s Compose file names, each with where it is mounted."""

    where = _KEEPS.get(name, ("/data",))
    last = [path.rpartition("/")[2] for path in where]
    return [(f"{name}_{'data' if len(where) == 1 else part}", path) for part, path in zip(last, where, strict=True)]


def _runtime(name, port):
    mounts = [
        {"type": "volume", "source": volume, "destination": path, "read_only": False}
        for volume, path in _volumes_of(name)
    ]
    if name == SOCKET_PROXY:
        mounts.append(SOCKET)
    if name == BUILT:
        mounts.append(_PHOTOS)
    if name == UNNAMED_IN:
        mounts.append(_UNNAMED)
    on_host = name == HOST_NETWORK
    return on_machine(
        container=name,
        stack=name,
        service=name,
        image_id=digest("image-id", name),
        **KEPT | ({"network_mode": "host", "user": "", "cap_add": ["NET_BIND_SERVICE", "CHOWN"]} if on_host else {}),
        privileged=False,
        mounts=mounts,
        # The reverse proxy is published on every address, as "80:80" publishes it.
        port_bindings=[
            {
                "container_port": f"{each}/tcp",
                "host_ip": "" if each in FRONT_DOOR_PORTS else LAN,
                "host_port": str(each),
            }
            for each in _published(name, port)
        ],
        exposed_ports=[DNS_PORT, *FRONT_DOOR_PORTS, port] if on_host else sorted({*_published(name, port), port}),
        started_at=iso(_up(name)),
        # What it used at the last sweep.
        memory_usage=_HOLDS[name][0] * 1_048_576,
        memory_usage_basis="anon",
        cpu_time=int(_up(name).total_seconds() * 1e9 * len(name) / 100),
        usage_read_at=iso(timedelta(minutes=4)),
        cpu_percent=round(0.4 + len(name) / 10, 1),
    )


def privileged():
    """The thumbnailer run privileged for the GPU it renders with, from a
    Compose file the apps repository holds: the hardening finding whose fix
    HQ proposes."""

    amend(portainer.RUNTIME_KIND, change={"privileged": True}, container=BUILT)


def _volumes():
    return [
        on_machine(
            type="volume",
            name=volume,
            driver="local",
            stack=name,
            created_at=iso(timedelta(days=200)),
            used_by=[
                {"container": name, "destination": path, "read_only": False},
                *(
                    [{"container": BUILT, "destination": _PHOTOS["destination"], "read_only": True}]
                    if name == "immich"
                    else []
                ),
            ],
        )
        for name, _port, _image in CONTAINERS
        for volume, path in _volumes_of(name)
    ] + [
        on_machine(
            type="volume",
            name=_UNNAMED["source"],
            driver="local",
            source=f"/var/lib/docker/volumes/{_UNNAMED['source']}/_data",
            created_at=iso(timedelta(days=200)),
            used_by=[{"container": UNNAMED_IN, "destination": _UNNAMED["destination"], "read_only": False}],
        )
    ]


def stack(name):
    """The Compose project of the app ``name``, as its machine's reading holds it."""

    return on_machine(
        name=name,
        source="compose",
        working_dir=f"/opt/apps/{name}",
        config_files=[f"/opt/apps/{name}/compose.yaml"],
        containers=[name],
    )


def _networks():
    """The proxy's network, one Compose made for its app, and Docker's own three."""

    apps = [name for name, _port, _image in CONTAINERS if name != HOST_NETWORK]
    for name, driver, subnets, joined in (
        ("proxy", "bridge", ["172.18.0.0/16"], apps),
        (f"{FRONT_DOOR}_default", "bridge", ["172.19.0.0/16"], [FRONT_DOOR]),
        ("bridge", "bridge", ["172.17.0.0/16"], []),
        ("host", "host", [], [HOST_NETWORK]),
        ("none", "null", [], []),
    ):
        yield on_machine(
            id=hexed("network", name), name=name, driver=driver, scope="local", subnets=subnets, containers=joined
        )


# The letters GitHub draws an advisory's id from.
_GHSA = "23456789cfghjmpqrvwx"


def _ghsa(name):
    """A stable advisory id for ``name``, in GitHub's form."""

    drawn = "".join(
        _GHSA[int(pair, 16) % len(_GHSA)] for pair in (hexed("ghsa", name)[i : i + 2] for i in range(0, 24, 2))
    )
    return f"GHSA-{drawn[:4]}-{drawn[4:8]}-{drawn[8:]}"


def _advisory(name, vulnerable, patched=""):
    return {
        "id": _ghsa(name),
        "severity": "high",
        "summary": f"Denial of service through crafted requests in {name}",
        "url": f"https://github.com/advisories/{_ghsa(name)}",
        "vulnerabilities": [[vulnerable, patched]],
    }


def _package_finding(name, severity, fixed=(), package="libssl3t64", installed="3.5.1-1"):
    return {
        "id": _ghsa(name),
        "package": package,
        "installed": installed,
        "fixed": list(fixed),
        "severity": severity,
        "summary": "Out-of-bounds read in X.509 name checks",
        "url": f"https://github.com/advisories/{_ghsa(name)}",
    }


# What OSV knows against the packages of each image that runs, and whether the
# newest release published still holds it. pocket-id's packages name a fix that
# no release carries (a newer one, in ``advised``, clears it); jellyfin's stay
# in the release after it, beside its own project's advisory, one in a Go
# module fixed on two of its major versions; and OSV
# was asked about one package fewer than immich's publisher lists.
PACKAGE_FINDINGS = {
    "pocket-id": (
        (
            _package_finding(
                "pocket-id-crypto", "high", ("v0.47.0",), package="golang.org/x/crypto", installed="v0.46.0"
            ),
            False,
        ),
    ),
    "jellyfin": (
        (_package_finding("jellyfin-openssl", "critical", ("3.5.1-1+deb13u1",)), True),
        (_package_finding("jellyfin-zlib", "high"), True),
        (
            _package_finding(
                "jellyfin-jwt",
                "medium",
                ("v4.5.2", "v5.2.2"),
                package="github.com/golang-jwt/jwt/v5",
                installed="v5.2.1",
            ),
            True,
        ),
    ),
}
UNASKED = {"immich": 1}


# Each upgrade a card can offer: a release that fixes what runs, one still
# affected, one that brings an advisory of its own, and a major move.
_PATCHED = {name: after(VERSIONS[name]) for name in ("immich", "pocket-id", "caddy", "portainer")}
_IMMICH, _POCKET_ID = (_PATCHED[name].removeprefix("v") for name in ("immich", "pocket-id"))
ADVISED_NEWER = {
    **OPENED,
    "immich": _PATCHED["immich"],
    "pocket-id": _PATCHED["pocket-id"],
    "adguard": major_after(VERSIONS["adguard"]),
}
ADVISED = {
    "immich": [_advisory("immich", f"< {_IMMICH}", _IMMICH)],
    "jellyfin": [_advisory("jellyfin", f"< {major_after(NEWER['jellyfin'])}")],
    "pocket-id": [
        _advisory("pocket-id-running", f"< {_POCKET_ID}", _POCKET_ID),
        _advisory("pocket-id-target", f">= {_POCKET_ID}"),
    ],
    # Against its newest release, so nothing published fixes it.
    "portainer": [_advisory("portainer", f"<= {VERSIONS['portainer']}")],
}


# A newer release of every app the apps repository holds an update of in a
# state of its own (``work.update_states``), and of one no repository holds.
UPDATES = {
    **NEWER,
    "home-automation": HOME_NEWEST,
    "immich": _PATCHED["immich"],
    "adguard": major_after(VERSIONS["adguard"]),
    "caddy": _PATCHED["caddy"],
    "portainer": _PATCHED["portainer"],
}


# A release between what runs and the newest of ``UPDATES``, so a container
# stands more than one release behind.
BETWEEN = {"adguard": after(VERSIONS["adguard"]), "home-automation": OPENED["home-automation"]}
# The release each open update moves to: Renovate's next step, below the
# newest of ``UPDATES``, a later release of its line for home-automation and
# a major beyond it for the DNS server.
OFFERED = {**UPDATES, **BETWEEN}


def updates_out():
    """The registries with a newer release of each app in ``UPDATES`` and
    ``CAPPED``, and of each in ``BETWEEN`` one before it."""

    _registries({**UPDATES, **CAPPED}, between=BETWEEN)


def shell_free():
    """``SHELL_FREE``'s image built on a distroless base, as its provenance
    says, and run with no health check, which Docker could not run in it; as
    are the image its host builds, which no package list tells of, and the
    reverse proxy's, whose list names a shell."""

    _name, _port, image = next(each for each in CONTAINERS if each[0] == SHELL_FREE)
    pinned = f"{image_ref(image).name}@{running_digest(image)}"

    def distroless(record):
        provenance = {
            **record["provenance"],
            "materials": ["pkg:docker/registry.example.com/distroless/static@nonroot"],
        }
        return {**record, "packages": _DISTROLESS[1], "provenance": provenance}

    amend(DIGEST_KIND, change=distroless, digest=pinned)
    for name in (SHELL_FREE, BUILT, FRONT_DOOR):
        amend(portainer.RUNTIME_KIND, change={"healthcheck": False, "health": ""}, container=name)
        amend(CONTAINER_KIND, change={"status": f"Up {UP_FOR.days} days"}, name=name)


def advised():
    """The registries and advisories of ``ADVISED``, and what is known against
    each image's packages: each upgrade card a vulnerable or older image can draw."""

    _registries(ADVISED_NEWER, ADVISED, packages=PACKAGE_FINDINGS, unasked=UNASKED)


def update_out():
    """The registries with home-automation's newer release out beside the estate's own (``OPENED``)."""

    _registries(OPENED)


def _registries(newer=NEWER, advisories=None, between=None, packages=frozendict(), unasked=frozendict()):
    """Each image as its registry publishes it, its source's releases, what its
    publisher attached to each digest it publishes, and those packages checked.
    A project on another git host has no releases HQ reads."""

    images: dict[str, dict[str, Any]] = {}
    upstreams: dict[str, dict[str, Any]] = {}
    attested, checked = [], []
    for name, _port, image in (*CONTAINERS, *EDGE_CONTAINERS):
        ref = image_ref(image)
        if name == BUILT or ref.name in images:
            continue
        source = SOURCES[name]
        releases = {ref.tag: running_digest(image)}
        for tag in ((between or {}).get(name), newer.get(name)):
            if tag:
                releases[tag] = digest(ref.name, tag)
        images[ref.name] = {
            "image": ref.name,
            "tags": list(releases),
            "digests": releases,
            "source": source,
            "version": ref.tag.removeprefix("v"),
            "read_at": stamp(timedelta(hours=3)),
        }
        repository = source.removeprefix("https://github.com/")
        if repository != source:
            upstreams.setdefault(
                repository,
                {
                    "repository": repository,
                    "url": source,
                    "releases": [
                        {
                            "tag": tagged,
                            "url": f"{source}/releases/tag/{tagged}",
                            "published_at": published(name, tag).isoformat(),
                        }
                        for tag in reversed(releases)
                        for tagged in [release_tag(name, tag)]
                    ],
                    "advisories": list((advisories or {}).get(name, ())),
                    "read_at": stamp(timedelta(hours=3)),
                },
            )
        base, listed = _BASES.get(name, _ALPINE)
        for tag, pin in releases.items():
            attested.append(_attested(f"{ref.name}@{pin}", ref.name, source, _built(name, tag), base, listed))
            checked.append(
                {
                    "digest": f"{ref.name}@{pin}",
                    "checked": len(listed) - unasked.get(name, 0),
                    "findings": [found for found, kept in packages.get(name, ()) if tag == ref.tag or kept],
                    "read_at": stamp(timedelta(hours=3)),
                }
            )
    store(IMAGE_KIND, *images.values())
    store(UPSTREAM_KIND, *upstreams.values())
    store(DIGEST_KIND, *attested)
    store(VULNERABILITY_KIND, *checked)


def _attested(pinned, image, source, built, base, packages):
    return {
        "digest": pinned,
        "image": image,
        "platform_digest": digest("platform", pinned),
        "packages": list(packages),
        "sbom": "spdx",
        "provenance": {
            "format": "https://slsa.dev/provenance/v1",
            "source": source,
            "revision": hexed("revision", pinned, length=40),
            "builder": "https://github.com/actions/runner",
            "finished_at": built.isoformat(),
            # Package URLs, whose qualifier keeps the digest's colon as written:
            # the Dockerfile frontend its `# syntax=` line names, its base, and
            # BuildKit's default SBOM generator, which listed its packages.
            "materials": [
                "pkg:docker/docker/dockerfile@1?platform=linux%2Famd64",
                # ast-grep-ignore: query-added-by-with-query
                f"pkg:docker/{base}?digest={digest('base', base)}",
                "pkg:docker/docker/buildkit-syft-scanner@stable-1?platform=linux%2Famd64",
            ],
        },
        "read_at": stamp(timedelta(hours=3)),
    }
