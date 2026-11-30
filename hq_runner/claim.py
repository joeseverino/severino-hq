"""A claim, read from the bridge's answer, and what it binds the worker to: a
run of one procedure, or a scan of their source.

What runs is decided here alone, from the worker's own configuration and the
procedure's record; nothing in a claim names a module, a callback, a connection
setting or an Ansible option.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import tracing
from .connections import PROFILE, READ_PROFILE, ConnectionsError, Target, profile

RUN_KIND = "automation.operation"
RUN_ACTION = "run"
# A scan reads which procedures the worker's own repository offers at the tip
# of its default branch (``catalog``); it names nothing of the repository.
SCAN_KIND = "automation.source"
SCAN_ACTION = "scan"
_REVISION = re.compile(r"[0-9a-f]{40}")


def capabilities(profile: str) -> tuple[str, ...]:
    """What a worker lent ``profile``'s logins claims: its runs and the tries
    of its logins (a scan of a playbook's record), and only the read
    profile's worker the source's scans, which need no login and report
    every worker's (``connections.runner_targets``)."""

    own = (f"{RUN_KIND}:{RUN_ACTION}", f"{RUN_KIND}:{SCAN_ACTION}")
    return (*own, f"{SCAN_KIND}:{SCAN_ACTION}") if profile == READ_PROFILE else own


class Refused(Exception):
    """A claim this worker will not run, and why; reported, never run."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True, slots=True)
class Procedure:
    """One procedure as this worker has it installed: the reviewed commit its
    project is checked out at, and its playbook within that project."""

    revision: str
    project_dir: Path
    playbook: str


# The procedure ``(procedure_id, revision, playbook)`` names, as this worker
# has it at that revision; None when it has no such procedure. It may refuse.
Installed = Callable[[str, str, str], Procedure | None]
# The connection a machine is reached through as a profile; None when none
# reaches it. It may raise ConnectionsError when the connections cannot be read.
Reach = Callable[[str, str], Target | None]


@dataclass(frozen=True, slots=True)
class Run:
    """A claimed run of one installed procedure."""

    operation: str
    generation: int
    procedure_id: str
    procedure: Procedure
    hosts: tuple[str, ...]
    # How each machine the run reaches is: each of ``hosts``, then each its
    # procedure's record delegates tasks to (``delegates_to``).
    logins: Mapping[str, Target]
    parameters: Mapping[str, Any]
    timeout_seconds: int
    # The privilege profile every login of the run is.
    profile: str = READ_PROFILE
    # A preview: Ansible's check mode, which HQ alone asks for (``RunInput.check``).
    check: bool = False

    @property
    def escalates(self) -> bool:
        """Whether the run may escalate: never through the read login."""

        return self.profile != READ_PROFILE


@dataclass(frozen=True, slots=True)
class Claimed:
    """What a claim answered: the operation's id and the generation its report
    names, before anything about it is trusted to run."""

    operation: str
    generation: int
    pending: Mapping[str, Any]

    def _scan_of(self, kind: str) -> bool:
        resource = self.pending.get("resource")
        named = resource.get("kind") if isinstance(resource, Mapping) else None
        return named == kind and self.pending["operation"].get("action") == SCAN_ACTION

    @property
    def scans(self) -> bool:
        """Whether this is a scan of the source rather than a run."""

        return self._scan_of(SCAN_KIND)

    @property
    def tries_logins(self) -> bool:
        """Whether this is a scan of a playbook's record: a try of the logins its runs play as."""

        return self._scan_of(RUN_KIND)


def claimed(pending: Mapping[str, Any]) -> Claimed | None:
    """The operation a claim answered, or None when nothing was waiting."""

    operation = pending.get("operation")
    if operation is None:
        return None
    if not isinstance(operation, Mapping) or not isinstance(operation.get("id"), str):
        raise Refused("Unrunnable", "The claim's answer names no operation id.")
    # A run's report names the generation it was asked of, any other work's
    # the generation of its record.
    named = pending.get("input") if operation.get("action") == RUN_ACTION else pending.get("resource")
    generation = named.get("generation") if isinstance(named, Mapping) else None
    if not isinstance(generation, int) or isinstance(generation, bool):
        # Without the generation its report cannot be accepted, so there is
        # nothing to say back; the lease lapses and HQ ends it as unknown.
        generation = -1
    return Claimed(operation["id"], generation, pending)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def bind(claim: Claimed, installed: Installed, reach: Reach) -> Run:
    """The run ``claim`` names, bound to the procedure ``installed`` resolves and
    the machines ``reach`` reaches, or ``Refused`` before anything runs."""

    pending = claim.pending
    operation = pending["operation"]
    resource = pending.get("resource")
    run_input = pending.get("input")
    if operation.get("action") != RUN_ACTION or not isinstance(resource, Mapping) or resource.get("kind") != RUN_KIND:
        raise Refused("Unrunnable", "The claim is not a run of an automation procedure.")
    if not isinstance(run_input, Mapping) or claim.generation < 0:
        raise Refused("Unrunnable", "The claim carries no run input, so there is nothing it was asked to run.")
    spec = resource.get("spec")
    spec = spec if isinstance(spec, Mapping) else {}
    procedure_id = _text(run_input.get("operation"))
    revision = _text(run_input.get("revision"))
    if procedure_id != _text(spec.get("operation")) or revision != _text(spec.get("revision")):
        raise Refused("Unrunnable", "The run's input names another procedure or revision than its record.")
    if not _REVISION.fullmatch(revision):
        raise Refused("Unrunnable", "The run names no reviewed commit.")
    playbook = _text(spec.get("playbook"))
    if not playbook:
        raise Refused("Unrunnable", "The procedure's record names no playbook.")
    hosts = run_input.get("hosts")
    parameters = run_input.get("parameters")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(host, str) and host for host in hosts):
        raise Refused("Unrunnable", "The run names no machine to run on.")
    if not isinstance(parameters, Mapping):
        raise Refused("Unrunnable", "The run's parameters are not an object.")
    # Anything but a plain boolean is refused, so no spelling of a preview runs for real.
    check = run_input.get("check", False)
    if not isinstance(check, bool):
        raise Refused("Unrunnable", "The run's check is neither true nor false.")
    timeout = spec.get("timeout_seconds")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout < 1:
        raise Refused("Unrunnable", "The procedure's record declares no timeout.")
    privilege = spec.get("privilege", "")
    if not isinstance(privilege, str) or (privilege and not PROFILE.fullmatch(privilege)):
        raise Refused("Unrunnable", "The procedure's record names a privilege that is no profile's name.")
    if spec.get("effect") == "read" and privilege:
        raise Refused("Unrunnable", "The procedure's record is a read that names a privilege.")
    delegates = spec.get("delegates_to", [])
    if not isinstance(delegates, list) or not all(isinstance(host, str) and host for host in delegates):
        raise Refused("Unrunnable", "The procedure's record names a machine to delegate to by no name.")
    login = profile(privilege)
    logins = {host: _reached(host, login, reach) for host in dict.fromkeys((*hosts, *delegates))}
    with tracing.span("resolve procedure", **{"hq.procedure": procedure_id}):
        procedure = installed(procedure_id, revision, playbook)
    if procedure is None:
        raise Refused("NotInstalled", f"This worker has no procedure {procedure_id} installed.")
    if procedure.revision != revision:
        raise Refused(
            "RevisionMismatch",
            f"The run was reviewed at {revision[:12]}, and this worker has {procedure.revision[:12]} installed.",
        )
    return Run(
        operation=claim.operation,
        generation=claim.generation,
        procedure_id=procedure_id,
        procedure=procedure,
        hosts=tuple(hosts),
        logins=logins,
        parameters=dict(parameters),
        timeout_seconds=timeout,
        profile=login,
        check=check,
    )


def _reached(host: str, login: str, reach: Reach) -> Target:
    try:
        target = reach(host, login)
    except ConnectionsError as exc:
        raise Refused("NoConnection", f"The worker's connections could not be read: {exc}.") from exc
    if target is None:
        raise Refused("NoConnection", f"No runner connection reaches {host} as the {login} profile.")
    return target
