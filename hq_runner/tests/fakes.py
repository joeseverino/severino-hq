"""A bridge, a runner and a scan's readers that stand in for HQ, ansible-runner,
ansible-doc and GitHub, so a pass of the worker runs whole with no host,
socket or credential.

The claim answers are shaped as the bridge contract's ``Pending`` (a claimed
run, with its ``input``, or a claimed scan), the runner replays events
ansible-runner 2.4.3 recorded from a real playbook run
(``recorded_events.json``), the role specs are what ansible-doc answered for
the example project's roles (``recorded_role_specs.json``, which the smoke
holds to a real ansible-doc), and a commit's verification is GitHub's answer
for one, in the shape its REST API documents.
"""

import copy
import json
import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hq_runner.claim import Procedure, Run
from hq_runner.worker import Ran

if TYPE_CHECKING:
    from hq_runner.connections import Target

REVISION = "0123456789abcdef0123456789abcdef01234567"
OTHER_REVISION = "89abcdef0123456789abcdef0123456789abcdef"
PROCEDURE = "example.service_restart"
# The privilege its sidecar in the example project names.
PRIVILEGE = "example.service_control"
OPERATION = "11111111-2222-4333-8444-555555555555"
APP = "app.example.com"
WORKER = "example-worker"
PLAYBOOK = "playbooks/restart.yml"
PROCEDURES = {PROCEDURE: Procedure(REVISION, Path("/srv/example/project"), PLAYBOOK)}
SSH_DIR = Path("/run/example/ssh")
# The logins the worker of a scan has, each a machine and a profile.
REACHES = ((APP, "read"), (APP, PRIVILEGE))


def connection(ref: str, **transport: str) -> dict[str, Any]:
    """One ssh_transport connection as the root renderer writes it into the
    connections document (``controller/api/hq-connections.openapi.json``)."""

    return {
        "ref": ref,
        "provider": "ssh",
        "manages": False,
        "store": {"vault": "Example", "item": f"example-{ref}"},
        "ssh_transport": {
            "host": "192.0.2.10",
            "host_key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAexample",
            "identity": f"example-{ref}-key",
            "port": "22",
            "user": "example-read",
            **transport,
        },
    }


def runner(machine: str, profile: str = "read", **transport: str) -> dict[str, Any]:
    """The worker's login to ``machine`` as ``profile``, under a ref of its own."""

    return connection(f"{machine}-{profile}", role="runner", machine=machine, profile=profile, **transport)


def write_connections(path: Path, *connections: Mapping[str, Any], schema_version: int = 2, mode: int = 0o600) -> Path:
    """A connections document at ``path``, this account's own file, as the renderer leaves it."""

    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"schema_version": schema_version, "connections": list(connections)}, handle)
    path.chmod(mode)
    return path


def installed(procedure_id: str, revision: str, playbook: str) -> Procedure | None:
    """The worker's procedures as a test has them, by id alone."""

    return PROCEDURES.get(procedure_id)


def reach(host: str, profile: str) -> Target | None:
    """The one machine a test's worker reaches, through its login as the
    example procedure's privilege."""

    from hq_runner.connections import Target

    if (host, profile) != (APP, PRIVILEGE):
        return None
    ref = f"{APP}-{profile}"
    return Target(ref, APP, profile, "192.0.2.10", 22, "example-change", SSH_DIR / ref, SSH_DIR / "known_hosts")


# Every event of the recorded run, in order: tasks that were fine, changed
# something, were hidden (no_log) and were skipped, then one that failed. The
# machine it ran on is rewritten to the one a fake run is on.
RECORDED: list[dict[str, Any]] = json.loads(
    Path(__file__).with_name("recorded_events.json").read_text("utf-8").replace('"localhost"', json.dumps(APP))
)
# A role's argument checks as ansible-runner 2.4.3 recorded them, Ansible's
# own before each role with an argument spec: one passed, the role's task,
# then one failed (``recorded_validation_events.json``).
CHECKED: list[dict[str, Any]] = json.loads(
    Path(__file__).with_name("recorded_validation_events.json").read_text("utf-8")
)
# Two runs ansible-runner 2.4.3 recorded that Ansible stopped before their
# first task: a role file that does not parse (``broken_role``) and a module
# from a collection the worker lacks (``missing_collection``). Each path is
# where the checkout sat on the machine that recorded it, rewritten to
# ``PROCEDURES``' project directory; the smoke holds each first error line to
# a real run.
STOPPED: dict[str, list[dict[str, Any]]] = json.loads(
    Path(__file__).with_name("recorded_stopped_events.json").read_text("utf-8")
)
# The run up to the task that failed, and its stats: a run that ends well.
WELL = [event for event in RECORDED if event.get("event_data", {}).get("task") != "Fail"]
# The stats event ansible-runner 2.4.3 recorded ending a real run whose play
# stated its result with ``ansible.builtin.set_stats``.
STATED: dict[str, Any] = json.loads(Path(__file__).with_name("recorded_stats_event.json").read_text("utf-8"))
# The stats event ansible-runner 2.4.3 recorded ending a real run on two
# machines, app.example.com and db.example.com, whose play stated a result,
# readings of two kinds and a preview for each, in separate set_stats tasks
# Ansible merged by machine, and one more task that stated a reading for
# elsewhere.example.com, outside its inventory, and stats of names no report
# carries (``preview``, ``extra``).
READINGS: dict[str, Any] = json.loads(Path(__file__).with_name("recorded_readings_event.json").read_text("utf-8"))
# One pass ansible-runner 2.4.3 recorded of a command task polling with
# ``until:`` that went again, its stdout the line it printed of how far it had
# got; the run's directory is rewritten to ``PROCEDURES``' project directory.
RETRY: dict[str, Any] = json.loads(Path(__file__).with_name("recorded_retry_event.json").read_text("utf-8"))
# A systemd_service task ansible-runner 2.4.3 and ansible-core 2.22 recorded
# polling a unit with ``until:``: its start, two passes that went again and its
# end, by when systemd had dropped the unit's line. ``systemctl`` was a script
# that answered as a unit at work does.
UNIT_POLLED: list[dict[str, Any]] = json.loads(Path(__file__).with_name("recorded_unit_events.json").read_text("utf-8"))
# A find ansible-runner 2.4.3 and ansible-core 2.22 recorded that could not
# examine one of its paths, which it ended well and warned of; its paths are
# rewritten under /srv/example.
WARNED: dict[str, Any] = json.loads(Path(__file__).with_name("recorded_warned_event.json").read_text("utf-8"))
# Two debug tasks ansible-runner 2.4.3 and ansible-core 2.22 recorded whose
# msg was data, a mapping then a list, not words; its paths are rewritten
# under /srv/example.
SAID_DATA: list[dict[str, Any]] = json.loads(Path(__file__).with_name("recorded_data_event.json").read_text("utf-8"))
# A task ansible-runner 2.4.3 and ansible-core 2.22 recorded on a machine
# whose ssh port refused the connection; its paths are rewritten under
# /srv/example. Then the same task where the machine answered and refused the
# login's key, its msg in the words OpenSSH says that in, as a live run said it.
UNREACHED: dict[str, Any] = json.loads(Path(__file__).with_name("recorded_unreachable_event.json").read_text("utf-8"))
KEY_REFUSED = copy.deepcopy(UNREACHED)
KEY_REFUSED["event_data"]["res"]["msg"] = (
    "Task failed: Failed to connect to the host via ssh: example-change@192.0.2.10: Permission denied (publickey)."
)
# Its task outcomes alone, one per task, so a test counts the tasks that ran.
OUTCOMES = [event for event in RECORDED if event["event"] in ("runner_on_ok", "runner_on_failed", "runner_on_skipped")]


def recorded(task: str, event: str) -> dict[str, Any]:
    """One recorded event, by its task's name and kind, to change in a test."""

    found = next(e for e in RECORDED if e["event"] == event and e["event_data"].get("task") == task)
    return copy.deepcopy(found)


# The fixture repository in Ansible's sample layout: playbooks, roles, an
# inventory and group_vars at its root, and things a scan reports beside them.
EXAMPLE_PROJECT = Path(__file__).with_name("example_project")
SCAN_OPERATION = "22222222-3333-4444-8555-666666666666"
SOURCE = "automation-source"
# What ``ansible-doc -t role -j <role>`` answered for each of the example
# project's roles, ``path`` aside, which is where the role sat on the machine
# that read it.
RECORDED_ROLE_SPECS: dict[str, Any] = json.loads(
    Path(__file__).with_name("recorded_role_specs.json").read_text("utf-8")
)
# GitHub's answer for one commit (``GET /repos/{owner}/{repo}/commits/{ref}``)
# as its REST API reference documents the response, cut to the members a
# verification is read from and those around them.
GITHUB_COMMIT: dict[str, Any] = {
    "sha": REVISION,
    "node_id": "C_kwDOAAAAAA",
    "commit": {
        "author": {"name": "Example", "email": "automation@example.com", "date": "2026-10-03T12:00:00Z"},
        "committer": {"name": "GitHub", "email": "noreply@github.com", "date": "2026-10-03T12:00:00Z"},
        "message": "procedures",
        "tree": {"sha": OTHER_REVISION, "url": "https://api.github.com/repos/example/automation/git/trees/x"},
        "comment_count": 0,
        "verification": {
            "verified": True,
            "reason": "valid",
            "signature": "-----BEGIN PGP SIGNATURE-----\n...\n-----END PGP SIGNATURE-----",
            "payload": "tree ...",
            "verified_at": "2026-10-03T12:00:01Z",
        },
    },
    "author": {"login": "example-author", "id": 1, "type": "User"},
    "committer": {"login": "web-flow", "id": 19864447, "type": "User"},
    "parents": [],
    "files": [],
}


def role_spec(role: str, playbook_dir: Path, project_dir: Path) -> Any:
    """A role's argument spec as ansible-doc answered it for the example project."""

    from hq_runner.ansible import entry_point

    del playbook_dir, project_dir
    # ansible-doc's answer for a role it cannot find is an empty object.
    return entry_point(role, {role: RECORDED_ROLE_SPECS[role]} if role in RECORDED_ROLE_SPECS else {})


# Some of the modules ``ansible-doc -l -j -t module`` lists in the worker's
# environment, each by its full name; the smoke holds each to that listing.
MODULES = frozenset(
    {
        "ansible.builtin.assert",
        "ansible.builtin.command",
        "ansible.builtin.copy",
        "ansible.builtin.debug",
        "ansible.builtin.import_playbook",
        "ansible.builtin.import_tasks",
        "ansible.builtin.include_role",
        "ansible.builtin.include_tasks",
        "ansible.builtin.include_vars",
        "ansible.builtin.pause",
        "ansible.builtin.set_fact",
        "ansible.builtin.set_stats",
        "ansible.builtin.systemd_service",
        "ansible.builtin.template",
        "ansible.posix.sysctl",
        "community.docker.current_container_facts",
        "community.docker.docker_compose_v2",
    }
)


def modules() -> frozenset[str]:
    """The modules the worker's Ansible finds, as ansible-doc lists them."""

    return MODULES


def verified(revision: str) -> dict[str, Any]:
    """The verification GitHub reports of any commit: signed and valid."""

    from hq_runner.catalog import verification

    return verification({**GITHUB_COMMIT, "sha": revision})


def scanned() -> dict[str, Any]:
    """A scan that finds nothing, for a pass that claims none."""

    raise AssertionError("this pass claimed no scan")


def scan_pending(*, generation: int = 1) -> dict[str, Any]:
    """A claimed scan as the bridge's claim answers it: no input, its record's
    generation."""

    return {
        "ok": True,
        "operation": {
            "id": SCAN_OPERATION,
            "resource": SOURCE,
            "action": "scan",
            "state": "claimed",
            "reason": "",
            "requested_actor": "example-person",
            "requested_interface": "web",
            "created_at": "2026-10-03T12:00:00+00:00",
            "completed_at": None,
            "claimed_by": WORKER,
            "lease_expires_at": "2026-10-03T12:02:00+00:00",
            "attempt_count": 1,
            "result": None,
            "correlation": "",
        },
        "schema_version": 1,
        "resource": {
            "key": SOURCE,
            "kind": "automation.source",
            "generation": generation,
            "enabled": True,
            "spec": {},
            "observed": {},
        },
    }


def pending(
    *,
    revision: str = REVISION,
    parameters: Mapping[str, Any] | None = None,
    timeout: int = 300,
    effect: str = "infrastructure_change",
    privilege: str = PRIVILEGE,
) -> dict[str, Any]:
    """A claimed run as the bridge's claim answers it."""

    return {
        "ok": True,
        "operation": {
            "id": OPERATION,
            "resource": "automation-example-service_restart",
            "action": "run",
            "state": "claimed",
            "reason": "",
            "requested_actor": "example-agent",
            "requested_interface": "mcp",
            "created_at": "2026-10-03T12:00:00+00:00",
            "completed_at": None,
            "claimed_by": WORKER,
            "lease_expires_at": "2026-10-03T12:02:00+00:00",
            "attempt_count": 1,
            "result": None,
            "correlation": "",
        },
        "schema_version": 1,
        "resource": {
            "key": "automation-example-service_restart",
            "kind": "automation.operation",
            "generation": 2,
            "enabled": True,
            "spec": {
                "operation": PROCEDURE,
                "revision": revision,
                "playbook": PLAYBOOK,
                "timeout_seconds": timeout,
                "retry": "never",
                "hosts": [],
                "effect": effect,
                "privilege": privilege,
            },
            "observed": {},
        },
        "input": {
            "generation": 2,
            "operation": PROCEDURE,
            "revision": revision,
            "parameters": dict(parameters or {"service": "web"}),
            "hosts": [APP],
            "correlation": "",
        },
    }


class Bridge:
    """HQ's side of the bridge: answers claims from a queue and renewals as
    told, and holds a run's tasks as its renewals last said them (``events``)."""

    def __init__(self, *claims: dict[str, Any], renewals: Iterable[dict[str, Any]] = ()) -> None:
        self.claims = list(claims)
        self.renewals = list(renewals)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reports: list[dict[str, Any]] = []
        self.progress: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        # Each run's tasks as its renewals last said them, by its operation.
        self.tasks: dict[str, list[dict[str, Any]]] = {}

    def claim(self, controller_id: str, *, profile: str, capabilities: Iterable[str], attempt: str) -> dict[str, Any]:
        self.calls.append(
            (
                "claim",
                {
                    "controller_id": controller_id,
                    "profile": profile,
                    "capabilities": tuple(capabilities),
                    "attempt": attempt,
                },
            )
        )
        return self.claims.pop(0) if self.claims else {"ok": True, "operation": None}

    def renew(self, controller_id: str, operation: str, *, progress: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(("renew", {"controller_id": controller_id, "operation": operation}))
        self.progress.append(dict(progress))
        if "events" in progress:
            self.events = self.tasks[operation] = list(progress["events"])
        if self.renewals:
            return self.renewals.pop(0)
        return {"ok": True, "continue": True, "reason": "", "lease_expires_at": "2026-10-03T12:04:00+00:00"}

    def report(self, controller_id: str, operation: str, report: Mapping[str, Any]) -> dict[str, Any]:
        self.calls.append(("report", {"controller_id": controller_id, "operation": operation}))
        self.reports.append(dict(report))
        return {"ok": True}


class Clock:
    """A monotonic clock a test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Runner:
    """ansible-runner's part: replays ``events``, asking ``should_stop`` after
    each as ansible-runner's loop asks its cancel callback, and ends as it would."""

    def __init__(
        self,
        events: Iterable[Mapping[str, Any]] = tuple(WELL),
        *,
        status: str = "successful",
        between: Callable[[], None] | None = None,
        preview: Mapping[str, bytes | None] | None = None,
    ) -> None:
        self.events = list(events)
        self.status = status
        self.between = between
        self.preview = dict(preview or {})
        self.runs: list[Run] = []

    def __call__(
        self, run: Run, *, on_event: Callable[[Mapping[str, Any]], None], should_stop: Callable[[], bool]
    ) -> Ran:
        self.runs.append(run)
        for event in self.events:
            on_event(copy.deepcopy(dict(event)))
            if self.between is not None:
                self.between()
            if should_stop():
                return Ran("canceled", self.preview)
        return Ran(self.status, self.preview)
