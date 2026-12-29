"""The containers on the host: what Portainer reads of them, and what the
public registries say about the images they run."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.observations import portainer
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.observations.public_registry import (
    DIGEST_KIND,
    IMAGE_KIND,
    UPSTREAM_KIND,
    VULNERABILITY_KIND,
)

from .names import (
    BUILT,
    CAPPED,
    CONTAINERS,
    EDGE_CONTAINERS,
    HQ_PULL_HEAD,
    HQ_SOURCE,
    LAN,
    MACHINE,
    NEWER,
    OPENED,
    PORTAINER,
    SOCKET_PROXY,
    SOURCES,
    UNCHECKABLE,
    container_id,
    digest,
    hexed,
    image_ref,
    iso,
    stamp,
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
# The packages each image's SBOM lists: a few, named the way OSV reads them.
PACKAGES = (
    "pkg:apk/alpine/busybox@1.36.1-r29",
    "pkg:apk/alpine/musl@1.2.5-r1",
    "pkg:apk/alpine/openssl@3.3.2-r1",
    "pkg:apk/alpine/zlib@1.3.1-r1",
)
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


def _published(name, port):
    if name == HOST_NETWORK:
        return []
    return [*(FRONT_DOOR_PORTS if name == FRONT_DOOR else ()), port]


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


def _environment(status="up", docker_version="27.3.1", taken=timedelta(minutes=4)):
    """The host's one Docker environment, as Portainer's snapshot ``taken`` ago says it."""

    return {
        "connection_ref": PORTAINER,
        "id": 1,
        "name": MACHINE,
        "host": MACHINE,
        "address": LAN,
        "local": True,
        "type": "docker",
        "status": status,
        "agent_version": "2.24.0",
        "docker_version": docker_version,
        "snapshot_at": iso(taken),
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
        "status": "Up 12 days (healthy)",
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
        created_at=iso(UP_FOR + timedelta(days=2)),
        size=180_000_000 + len(name) * 9_000_000,
        containers=[{"container": name, "reference": started_by(name, image), "service": name}],
    )


def recreated(name, image):
    """``name``'s declared container recreated on ``image``, as Portainer lists it and the image it pulled."""

    (port,) = (port for each, port, _image in CONTAINERS if each == name)
    amend(CONTAINER_KIND, change=_running(name, port, image), name=name)
    amend(portainer.IMAGE_KIND, change=_pulled(name, image), id=digest("image-id", name))


def started(name, at):
    """``name``'s container started ``at``, after the rest of its machine."""

    amend(CONTAINER_KIND, change={"status": f"Up {(timezone.now() - at).days} days (healthy)"}, name=name)
    amend(portainer.RUNTIME_KIND, change={"started_at": at.isoformat()}, container=name)


# The photo library's volume, which the thumbnailer reads beside it.
_PHOTOS = {"type": "volume", "source": "immich_data", "destination": "/photos", "read_only": True}


# The volume its image declares, which Docker named as nobody else did.
_UNNAMED = {
    "type": "volume",
    "source": hexed("volume", FRONT_DOOR),
    "destination": "/etc/letsencrypt",
    "read_only": False,
}


def _runtime(name, port):
    mounts = [{"type": "volume", "source": f"{name}_data", "destination": "/data", "read_only": False}]
    if name == SOCKET_PROXY:
        mounts.append(
            {"type": "bind", "source": "/var/run/docker.sock", "destination": "/var/run/docker.sock", "read_only": True}
        )
    if name == BUILT:
        mounts.append(_PHOTOS)
    if name == FRONT_DOOR:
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
        exposed_ports=[DNS_PORT, *FRONT_DOOR_PORTS, port] if on_host else _published(name, port),
        started_at=iso(UP_FOR),
        # What it used at the last sweep: a few hundred megabytes, a little CPU.
        memory_usage=(48 + 16 * len(name)) * 1_048_576,
        memory_usage_basis="anon",
        cpu_time=int(UP_FOR.total_seconds() * 1e9 * len(name) / 100),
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
            name=f"{name}_data",
            driver="local",
            stack=name,
            created_at=iso(timedelta(days=200)),
            used_by=[
                {"container": name, "destination": "/data", "read_only": False},
                *(
                    [{"container": BUILT, "destination": _PHOTOS["destination"], "read_only": True}]
                    if name == "immich"
                    else []
                ),
            ],
        )
        for name, _port, _image in CONTAINERS
    ] + [
        on_machine(
            type="volume",
            name=_UNNAMED["source"],
            driver="local",
            source=f"/var/lib/docker/volumes/{_UNNAMED['source']}/_data",
            created_at=iso(timedelta(days=200)),
            used_by=[{"container": FRONT_DOOR, "destination": _UNNAMED["destination"], "read_only": False}],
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


def _package_finding(name, severity, fixed=(), package="openssl", installed="3.3.2-r1"):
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
# newest release published still holds it. forgejo's packages name a fix that
# no release carries (a newer one, in ``advised``, clears it); jellyfin's stay
# in the release after it, beside its own project's advisory, one in a Go
# module fixed on two of its major versions; and OSV
# was asked about one package fewer than immich's publisher lists.
PACKAGE_FINDINGS = {
    "forgejo": ((_package_finding("forgejo-openssl", "high", ("3.3.3-r0",)), False),),
    "jellyfin": (
        (_package_finding("jellyfin-openssl", "critical", ("3.3.3-r0",)), True),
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
ADVISED_NEWER = {
    **OPENED,
    "immich": "v1.120.1",
    "jellyfin": "10.10.1",
    "forgejo": "9.0.2",
    "adguard": "v1.0.0",
}
ADVISED = {
    "immich": [_advisory("immich", "< 1.120.1", "1.120.1")],
    "jellyfin": [_advisory("jellyfin", "< 10.11.0")],
    "forgejo": [_advisory("forgejo-running", "< 9.0.2", "9.0.2"), _advisory("forgejo-target", ">= 9.0.2")],
    # Against its newest release, so nothing published fixes it.
    "portainer": [_advisory("portainer", "<= 2.24.0")],
}


# A newer release of every app the apps repository holds an update of in a
# state of its own (``work.update_states``), and of one no repository holds.
UPDATES = {
    **NEWER,
    "home-automation": "2024.12.2",
    "immich": "v1.120.1",
    "adguard": "v1.0.0",
    "caddy": "2.10.2",
    "portainer": "2.24.1",
}


# A release between what runs and the newest of ``UPDATES``, so a container
# stands more than one release behind.
BETWEEN = {"adguard": "v0.107.56", "home-automation": OPENED["home-automation"]}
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
        return {**record, "packages": PACKAGES[1:], "provenance": provenance}

    amend(DIGEST_KIND, change=distroless, digest=pinned)
    for name in (SHELL_FREE, BUILT, FRONT_DOOR):
        amend(portainer.RUNTIME_KIND, change={"healthcheck": False, "health": ""}, container=name)
        amend(CONTAINER_KIND, change={"status": "Up 12 days"}, name=name)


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
    What runs was released three weeks ago; a newer release, where there is
    one, four days ago, and one ``between`` them eleven days ago."""

    published, upstreams, attested, checked = [], [], [], []
    for name, _port, image in (*CONTAINERS, *EDGE_CONTAINERS):
        if name == BUILT:
            continue
        ref = image_ref(image)
        source = SOURCES[name]
        releases = {ref.tag: (running_digest(image), timedelta(days=20))}
        if tag := (between or {}).get(name):
            releases[tag] = (digest(ref.name, tag), timedelta(days=11))
        if name in newer:
            releases[newer[name]] = (digest(ref.name, newer[name]), timedelta(days=4))
        published.append(
            {
                "image": ref.name,
                "tags": list(releases),
                "digests": {tag: pin for tag, (pin, _age) in releases.items()},
                "source": source,
                "version": ref.tag.removeprefix("v"),
                "read_at": stamp(timedelta(hours=3)),
            }
        )
        repository = source.removeprefix("https://github.com/")
        if name == UNCHECKABLE:
            refused = f"GitHub has no public repository {repository}."
            upstreams.append({"repository": repository, "unread": refused, "read_at": stamp(timedelta(hours=3))})
            pin, age = releases[ref.tag]
            attested.append({**_attested(f"{ref.name}@{pin}", ref.name, source, age), "packages": [], "sbom": ""})
            continue
        upstreams.append(
            {
                "repository": repository,
                "url": source,
                "releases": [
                    {"tag": tag, "url": f"{source}/releases/tag/{tag}", "published_at": stamp(age)}
                    for tag, (_pin, age) in reversed(releases.items())
                ],
                "advisories": list((advisories or {}).get(name, ())),
                "read_at": stamp(timedelta(hours=3)),
            }
        )
        for tag, (pin, age) in releases.items():
            attested.append(_attested(f"{ref.name}@{pin}", ref.name, source, age))
            checked.append(
                {
                    "digest": f"{ref.name}@{pin}",
                    "checked": len(PACKAGES) - unasked.get(name, 0),
                    "findings": [found for found, kept in packages.get(name, ()) if tag == ref.tag or kept],
                    "read_at": stamp(timedelta(hours=3)),
                }
            )
    store(IMAGE_KIND, *published)
    store(UPSTREAM_KIND, *upstreams)
    store(DIGEST_KIND, *attested)
    store(VULNERABILITY_KIND, *checked)


def _attested(pinned, image, source, released):
    return {
        "digest": pinned,
        "image": image,
        "platform_digest": digest("platform", pinned),
        "packages": list(PACKAGES),
        "sbom": "spdx",
        "provenance": {
            "format": "https://slsa.dev/provenance/v1",
            "source": source,
            "revision": hexed("revision", pinned, length=40),
            "builder": "https://github.com/actions/runner",
            "finished_at": stamp(released + timedelta(days=1)),
            # Package URLs, whose qualifier keeps the digest's colon as written:
            # the Dockerfile frontend its `# syntax=` line names, its base, and
            # BuildKit's default SBOM generator, which listed its packages.
            "materials": [
                "pkg:docker/docker/dockerfile@1?platform=linux%2Famd64",
                # ast-grep-ignore: query-added-by-with-query
                f"pkg:docker/alpine@3.20?digest={digest('alpine', '3.20')}",
                "pkg:docker/docker/buildkit-syft-scanner@stable-1?platform=linux%2Famd64",
            ],
        },
        "read_at": stamp(timedelta(hours=3)),
    }
