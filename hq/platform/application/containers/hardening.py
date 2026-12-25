"""The compose change that meets each "Runtime" check a container fails.

Derived from what HQ already read of the container (Docker's inspect,
``portainer.runtime``, its mounts) and written for its own compose service, so
the operator pastes it rather than composing it. A met check, or one HQ could
not read, gets no change; one that can break the container carries its
``caution``, and one HQ cannot write is an ``Unwritten`` naming what is missing.
"""

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.portainer import (
    CONTAINER_KIND,
    UNNAMED_VOLUME,
    PortBinding,
    RuntimeMount,
    RuntimeRecord,
)

from ..action_links import Press, open_link
from ..checks import Check, Standing
from ..entity_links import container_link
from ..findings.standard import Help
from ..findings.steps import Do
from ..labels import prose
from ..resource_capabilities import UPDATE_CAPABILITY
from ..standards import INTENDED
from ..ui import ended
from .standard import (
    POWERFUL_CAPABILITIES,
    ROOT_POSTURE,
    holds_socket,
    privileged_ports,
    root_ports,
    writable_system_binds,
)
lazy from ..adoption import ADOPT
lazy from ..exposure import listening_ports
lazy from ..upgrades import data_of

if TYPE_CHECKING:
    from .running import Container

# Where HQ has no reading of what it uses: enough for most small services,
# said as a starting point rather than a measurement.
DEFAULT_MEMORY = "512m"
MEBIBYTE = 1024 * 1024
# Health endpoints images document, by the image as people write it:
# (container port, path). Asked by a client in the image, so only of an image with a shell.
KNOWN_HEALTH = {
    "grafana/grafana": ("3000", "/api/health"),
    "prom/prometheus": ("9090", "/-/healthy"),
    "prom/alertmanager": ("9093", "/-/healthy"),
    # --http-address and --ping-path at their defaults.
    "quay.io/oauth2-proxy/oauth2-proxy": ("4180", "/ping"),
}
# Images whose default flavor has no shell, and the tag suffix of the
# flavor of the same release that has one, which a health check can run in.
SHELL_FLAVOR = {"quay.io/oauth2-proxy/oauth2-proxy": "-alpine"}
# Images whose default flavor runs as root, and the tag suffix of the
# flavor of the same release that runs as an ordinary user, uid 1000.
ROOTLESS_FLAVOR = {"louislam/uptime-kuma": "-rootless"}
# A shell-free image's own probe that says nothing of the service it runs,
# and why: a health check on it would fail or pass for the wrong reason.
UNFIT_PROBE = {
    "portainer/agent": "Its image's own probe, /app/healthy, says only whether an Edge agent reached Portainer.",
}
# The user a derived ``user:`` names: the first ordinary user on most
# machines, or the account the image itself declares for its program.
NON_ROOT = "1000:1000"
IMAGE_USER = {"nginx": "101:101"}


@dataclass(frozen=True, slots=True)
class Change:
    """Compose keys to set under its service, and what they can break."""

    checks: tuple[str, ...]
    key: str
    yaml: str
    caution: str = ""


@dataclass(frozen=True, slots=True)
class Removal:
    """A key to delete from its service, a setting with no value that undoes
    it, and its lines as the service holds them."""

    check: str
    key: str
    lines: tuple[str, ...]
    caution: str = ""


@dataclass(frozen=True, slots=True)
class Edit:
    """The one edit of a service's keys that meets a check, as a proposal
    makes it: the keys it sets as one YAML mapping, the keys it removes, and
    what it can break."""

    set: str
    remove: tuple[str, ...]
    cautions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Unwritten:
    """A check HQ cannot write the change for, and why."""

    check: str
    reason: str
    # The step in its place, where the check's own would ask what cannot be done.
    text: str = ""


@dataclass(frozen=True, slots=True)
class Hardening:
    container: Any
    service: str
    changes: tuple[Change, ...] = ()
    removals: tuple[Removal, ...] = ()
    unwritten: tuple[Unwritten, ...] = ()

    @property
    def compose_file(self) -> str:
        files = self.container.compose_files
        return files[0] if files else ""

    def step(self, check: Check) -> Do | None:
        """Its fix for ``check`` as one step under that check's finding: the
        compose lines that meet it, with what they can break, or why HQ cannot
        write them."""

        if (fix := check.fix) is None:
            return None
        where = self.compose_file or "its compose file"
        then = f"Then run docker compose up -d {self.service} in its directory."
        if (edit := self.edit(check.id)) is not None:
            removed = [line for removal in self.removals if removal.check == check.id for line in removal.lines]
            if not edit.set:
                return replace(fix, text=f"Remove from {where}", value="\n".join(removed), notes=(*edit.cautions, then))
            also = (ended(f"Remove {get_text_list(removed, 'and')}"),) if removed else ()
            value = f"services:\n  {self.service}:\n{_indent(edit.set, 4)}"
            return replace(fix, text=f"Set in {where}", value=value, notes=(*also, *edit.cautions, then))
        for gap in self.unwritten:
            if gap.check == check.id:
                return replace(fix, text=gap.text or fix.text, notes=(gap.reason,))
        return None

    def edit(self, check_id: str) -> Edit | None:
        """The edit of its service that meets ``check_id``, None where HQ wrote none."""

        changes = [change for change in self.changes if check_id in change.checks]
        removals = [removal for removal in self.removals if removal.check == check_id]
        if not changes and not removals:
            return None
        said = (*(removal.caution for removal in removals), *(change.caution for change in changes))
        cautions = tuple(caution for caution in said if caution)
        return Edit("\n".join(change.yaml for change in changes), tuple(each.key for each in removals), cautions)

    def covers(self, check_id: str) -> bool:
        """Whether HQ wrote a change (or a removal) that meets ``check_id``."""

        return self.edit(check_id) is not None


def hardening_of(container: Any) -> Hardening:
    """The compose change for every unmet check of ``container`` that one meets."""

    unmet = {result.check.id for result in container.posture.results if result.state == Standing.UNMET}
    # A check no runtime was read for is unread, never unmet, so no builder of one reads it.
    runtime = container.runtime
    service = (runtime.service if runtime is not None else "") or container.running.name
    changes: list[Change] = []
    removals: list[Removal] = []
    unwritten: list[Unwritten] = []
    for build in _BUILDERS:
        for found in build(container, runtime, unmet):
            if isinstance(found, Change):
                changes.append(found)
            elif isinstance(found, Removal):
                removals.append(found)
            else:
                unwritten.append(found)
    return Hardening(container, service, tuple(changes), tuple(removals), tuple(unwritten))


def _indent(text: str, width: int) -> str:
    return "\n".join(" " * width + line for line in text.splitlines())


def _listed(key: str, values) -> str:
    return f"{key}:\n" + "\n".join(f'  - "{value}"' for value in values)


def _privileged(_container, _runtime, unmet):
    if "not-privileged" in unmet:
        yield Change(
            ("not-privileged",),
            "privileged",
            "privileged: false",
            "Anything it used privileged mode for, a device or a capability, then needs a line of its own.",
        )


def _process_namespace(_container, _runtime, unmet):
    if "own-process-namespace" in unmet:
        yield Removal("own-process-namespace", "pid", ("pid: host",))


def _security_options(_container, runtime, unmet):
    """``security_opt`` once, for both checks it can fail: what it keeps
    without the unconfined options, and no-new-privileges added."""

    wanted = {"confined", "no-new-privileges"} & unmet
    if not wanted:
        return
    options = list(runtime.security_opt)
    unconfined = [option for option in options if option.endswith(("=unconfined", ":unconfined"))]
    # Never empty: no-new-privileges is either kept, being met, or added.
    kept = [
        option
        for option in options
        if option not in unconfined and not ("no-new-privileges" in wanted and option.startswith("no-new-privileges"))
    ]
    if "no-new-privileges" in wanted:
        kept.append("no-new-privileges:true")
    cautions = []
    if "no-new-privileges" in wanted:
        cautions.append("A program that needs setuid to work (sudo, su) can no longer gain root.")
    if "confined" in wanted:
        cautions.append("System calls the default profile blocks now fail.")
    yield Change(tuple(sorted(wanted)), "security_opt", _listed("security_opt", kept), prose(*cautions))


def _system_paths(container, _runtime, unmet):
    if "no-system-path-writable" not in unmet:
        return
    mounts = container.mounts or ()
    offending = writable_system_binds(mounts, docker_held=holds_socket(container))
    yield Change(
        ("no-system-path-writable",),
        "volumes",
        "volumes:\n" + "\n".join(_mount(mount, mount.read_only or mount in offending) for mount in mounts),
        "Writes there fail, docker cp included, so a deploy that copies a file into that path breaks. "
        "This list replaces its volumes; every other mount is kept as it is.",
    )


def _mount(mount: RuntimeMount, read_only: bool) -> str:
    """One mount in Compose's long form, since a missing source of a bind in
    the short form is made as an empty folder."""

    lines = [f"type: {mount.type}"]
    # Docker makes up an unnamed volume's name again, so Compose is given only where it mounts.
    if mount.source and mount.called != UNNAMED_VOLUME:
        lines.append(f'source: "{mount.source}"')
    lines.append(f'target: "{mount.destination}"')
    if read_only:
        lines.append("read_only: true")
    if mount.type == "bind":
        lines += ["bind:", "  create_host_path: false"]
    return "  - " + _indent("\n".join(lines), 4).lstrip()


def _capabilities(container, runtime, unmet):
    if "no-powerful-capability" not in unmet or ("not-root" in unmet and _must_be_root(container)):
        return
    added = list(runtime.cap_add)
    kept = [cap for cap in added if cap not in POWERFUL_CAPABILITIES]
    if privileged_ports(container) and "NET_BIND_SERVICE" not in kept:
        kept.append("NET_BIND_SERVICE")
    powerful = [cap for cap in added if cap in POWERFUL_CAPABILITIES]
    yaml = 'cap_drop:\n  - "ALL"\n' + (_listed("cap_add", kept) if kept else "cap_add: []")
    yield Change(
        ("no-powerful-capability",),
        "cap_drop",
        yaml,
        f"Drops {', '.join(powerful)}, and Docker's defaults with it: if it changes file owners, binds a port under 1024 "
        "or switches user, add CHOWN, NET_BIND_SERVICE or SETUID and SETGID back.",
    )


def _devices(_container, runtime, unmet):
    if "no-devices" in unmet:
        yield Removal(
            "no-devices",
            "devices",
            tuple(f"devices: {device}" for device in runtime.devices),
            "The hardware is no longer reachable from inside it.",
        )


def _network(container, _runtime, unmet):
    """Off the host's network, onto the bridge Docker gives it, publishing on
    this machine's loopback each port it listened on there, so what reached
    it on the machine still does."""

    if "own-network" not in unmet:
        return
    served = [str(port) for port in sorted(listening_ports(container))]
    unserved = "" if served else "HQ read no port it serves: publish each one under ports:, or nothing reaches it."
    yield Removal("own-network", "network_mode", ("network_mode: host",), unserved)
    if not served:
        return
    yield Change(
        ("own-network",),
        "ports",
        _listed("ports", [f"127.0.0.1:{port}:{port}" for port in served]),
        f"Publishes {get_text_list(served, 'and')}, the ports its image says it serves, on this machine alone. "
        "Its program must listen on every address of its own, not 127.0.0.1, and what it trusts as a "
        "proxy's address becomes the bridge's gateway.",
    )


def _ports(_container, runtime, unmet):
    if "ports-bound" not in unmet:
        return
    lines = []
    for binding in runtime.port_bindings:
        address = "127.0.0.1" if binding.host_ip in ("", "0.0.0.0", "::") else binding.host_ip  # noqa: S104 - read from a binding to narrow it, never bound
        line = f"{address}:{binding.host_port}:{_port(binding)}"
        if line not in lines:
            lines.append(line)
    yield Change(
        ("ports-bound",),
        "ports",
        _listed("ports", lines),
        "Only this machine can reach it on 127.0.0.1. If another machine reaches it directly, put the address it "
        "reaches it at in its place.",
    )


def _port(binding: PortBinding) -> str:
    """``80`` for ``80/tcp``, ``53/udp`` as it is."""

    return binding.container_port.removesuffix("/tcp")


def _memory(_container, runtime, unmet):
    if "memory-limited" not in unmet:
        return
    used = runtime.memory_usage
    if used:
        limit = f"{max(64, -(-2 * used // (64 * MEBIBYTE)) * 64)}m"
        caution = f"Twice the {used // MEBIBYTE}m it was using when read, rounded up."
    else:
        limit = DEFAULT_MEMORY
        caution = (
            f"HQ has no reading of what it uses, so {DEFAULT_MEMORY} is a starting point: if it is killed "
            "for running out of memory, increase it."
        )
    yield Change(("memory-limited",), "mem_limit", f"mem_limit: {limit}", caution)


def _health(container, runtime, unmet):
    if "health-checked" not in unmet:
        return
    image = container.standing.image.short
    flavor = SHELL_FLAVOR.get(image, "") if container.standing.shell_free else ""
    if container.standing.shell_free and not (flavor and container.standing.tag):
        yield Unwritten(
            "health-checked",
            UNFIT_PROBE.get(image, "Its image has no shell, so Docker cannot check it from inside."),
            "Serve it under a name HQ checks, or reach it through a connection HQ calls.",
        )
        return
    flavored = _flavored(container, flavor) if flavor else ""
    known = KNOWN_HEALTH.get(image)
    if known:
        port, path = known
        why = "the health endpoint its image documents"
    else:
        port, path = _served_port(runtime)
        why = ""
    if not port:
        yield Unwritten(
            "health-checked",
            "It publishes no port and HQ knows no health endpoint for its image. "
            "Add a healthcheck: whose test command fails when the service does.",
        )
        return
    url = f"http://127.0.0.1:{port}{path}"
    asks = ended(f"Asks {why}" if why else f"Assumes port {port} answers HTTP at {path}")
    yield Change(
        ("health-checked",),
        "healthcheck",
        (f'image: "{flavored}"\n' if flavored else "") + "healthcheck:\n"
        f'  test: ["CMD-SHELL", "wget -q --spider {url} || exit 1"]\n'
        "  interval: 30s\n  timeout: 5s\n  retries: 3",
        f"{asks} Runs its image's {flavor.removeprefix('-')} flavor of the same release, which has wget."
        if flavored
        else f"{asks} Needs wget in the image. With curl, use curl -fsS. With neither, use a check the image ships.",
    )


def _flavored(container, suffix: str) -> str:
    """The image it runs, the same release in the flavor its tag's ``suffix``
    names, by tag alone: its registry's digest for it is pinned by the next
    update."""

    image = container.standing.image
    return f"{image.short}:{container.standing.tag}{suffix}"


def _served_port(runtime: RuntimeRecord) -> tuple[str, str]:
    for binding in runtime.port_bindings:
        port = _port(binding)
        if port.isdigit():
            return port, "/"
    return "", ""


def _user(container, runtime, unmet):
    if "not-root" not in unmet:
        return
    if _must_be_root(container):
        yield Change(
            ("not-root", *({"no-powerful-capability"} & unmet)),
            "cap_drop",
            ROOT_POSTURE,
            "It runs as root, which binding a port under 1024 on the host's network takes, with every other "
            "capability dropped: anything else it did as root (changing file owners, for one) then fails.",
        )
        return
    image = container.standing.image.short
    user = IMAGE_USER.get(image, NON_ROOT)
    kept = data_of(container.mounts)
    data = [mount.source for mount in kept if mount.type == "bind"]
    volumes = [mount.source for mount in kept if mount.type == "volume"]
    owned = [
        *((f"chown -R {user} {' '.join(data)}",) if data else ()),
        *(f"docker run --rm -v {volume}:/data alpine chown -R {user} /data" for volume in volumes),
    ]
    caution = (
        f"Its files must be readable by {user} and its data writable: run {get_text_list(owned, 'and')} first."
        if owned
        else "An image that expects root (installing or changing owners as it starts) refuses to run."
    )
    if (rootless := ROOTLESS_FLAVOR.get(image)) and container.standing.tag:
        yield Change(
            ("not-root",),
            "image",
            f'image: "{_flavored(container, rootless)}"',
            f"Runs its image's {rootless.removeprefix('-')} flavor of the same release, as uid 1000. " + caution,
        )
        return
    yaml = f'user: "{user}"'
    if low := privileged_ports(container):
        caution += (
            f" It binds {get_text_list(low, 'and')} on the host's network, which takes NET_BIND_SERVICE, "
            "and its image must grant that to its program."
        )
        added = list(runtime.cap_add)
        if "no-powerful-capability" not in unmet and "NET_BIND_SERVICE" not in added:
            yaml += "\n" + _listed("cap_add", [*added, "NET_BIND_SERVICE"])
    yield Change(("not-root",), "user", yaml, caution)


def _must_be_root(container) -> bool:
    return bool(root_ports(container, waived=container.posture.state_of("no-new-privileges") == INTENDED))


def _socket(_container, _runtime, unmet):
    if "no-docker-socket" in unmet:
        yield Unwritten(
            "no-docker-socket",
            "HQ cannot tell which Docker calls it needs, so it cannot write a socket proxy. "
            "If it is meant to control Docker, mark it, and HQ stops warning about it.",
        )


_BUILDERS = (
    _privileged,
    _socket,
    _process_namespace,
    _security_options,
    _system_paths,
    _capabilities,
    _user,
    _devices,
    _network,
    _ports,
    _memory,
    _health,
)


def adopts(token: str, intent: str) -> Press:
    """Take on the running container ``token`` names: HQ plans and hardens only what it watches."""

    record = {"kind": CONTAINER_KIND, "token": token}
    return Press(ADOPT, record, intent=intent)


def help_for(item: Container, check: Check) -> Help:
    """What a finding that ``item`` fails ``check`` offers, on its page and on
    Needs you alike: the compose change that meets it, and the update that
    adopts it or marks the check as one its job requires (``_intended``)."""

    from ..app_update_open import fix_press

    remedies = (_intended(item, check),) if item.running.watcher else (adopts(item.running.token, "Adopt container"),)
    step = item.hardening.step(check)
    # Fixing it comes before marking it intended, where HQ can fix it.
    fix = fix_press(item, check.id)
    fixes = (*((fix,) if fix else ()), *remedies)
    # Each check's press is offered on the container's page, which a row
    # failing several opens instead, by its kind since the row names it.
    page = container_link(item.machine.name, item.running.name, item.running.watcher).url
    at = next(iter(open_link("container", page)), None)
    return Help(fixes=(*(replace(each, page=at) for each in fixes), *((step,) if step else ())))


def _intended(item: Container, check: Check) -> Press:
    """Its declaration's form, opened with ``check`` marked as one its job
    requires: as holding the socket, or among ``by_design`` with the reason
    the operator writes there, which saving confirms."""

    asked = (
        {"holds_docker_socket": "true"} if check.id == "no-docker-socket" else {"by_design": json.dumps({check.id: ""})}
    )
    return Press(UPDATE_CAPABILITY, item.running.watcher, asked, intent=INTENDED_INTENT)


INTENDED_INTENT = "Mark as intended"
