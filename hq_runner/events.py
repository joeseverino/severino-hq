"""A run's task outcomes, struck of secrets and held to the bridge's bounds, and what its playbook stated.

An event takes six fields of what Ansible said, never its whole result, so
what a module returned beside its message and its warnings never leaves the
worker, and no program's output does. A task that polls with ``until:`` stands as started
until it ends: a pass that goes again is no event. HQ strikes known
credential shapes again at the bridge; this is the worker's own strike, of
what it alone knows to be secret.
"""

import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

from .connections import Target
from .secret_words import NAMED, NAMES, PRIVATE_KEY

# The bridge contract's RunEvent bounds, and its report's.
HOST_LIMIT = 253
TASK_LIMIT = 200
MESSAGE_LIMIT = 500
WARNINGS_LIMIT = 10
EVENT_LIMIT = 200

REDACTED = "[redacted]"
HIDDEN = "The task's output is hidden (no_log)."

# A task under way on a machine, until its outcome takes its place (``Tasks``).
STARTED = "started"
# Ansible's host events, by the outcome each reports.
_OUTCOMES = {
    "runner_on_start": STARTED,
    "runner_on_ok": "ok",
    "runner_on_failed": "failed",
    "runner_on_skipped": "skipped",
    "runner_on_unreachable": "unreachable",
}
# A machine Ansible could not reach that answered and refused the login's key:
# its unreachable result's msg carries OpenSSH's own words for that
# (``sshconnect2.c``), as Ansible's ssh connection passes them on
# (``ansible/plugins/connection/ssh.py``, ``_handle_failure``).
LOGIN_REFUSED = "refused"
_KEY_REFUSED = "Permission denied ("

# ansible-runner names every result by the play's host (``awx_display.py``,
# ``'host': result._host.get_name()``), whichever machine a task was delegated
# to. ansible-core 2.22 puts that machine in the result as
# ``_ansible_delegated_vars``' ``ansible_delegated_host`` once the task's action
# returns (``executor/task_executor.py``, lines 637-652), but a result that
# could not reach its machine is built from the connection's error instead
# (``TaskExecutor._execute``, lines 325-329) and carries none; Ansible's own
# callbacks then read the task's ``delegate_to`` (``plugins/callback/__init__.py``,
# line 256), which ansible-runner does not pass on. So a machine not reached is
# told by the address OpenSSH's words in its message name, the port it could not
# connect to (``sshconnect.c``) or the login whose key it refused
# (``sshconnect2.c``), held to the run's own logins.
_DELEGATED = "_ansible_delegated_vars"
# A login starts a word: tried at every position of a long message without
# that, the search is quadratic in the message's length.
_SSH_NAMED = re.compile(
    r"connect to host (?P<host>\S+) port (?P<port>\d+):|(?<!\S)(?P<user>[^\s@]+)@(?P<at>\S+): Permission denied \("
)

# The action of Ansible's own check of a role's arguments, which it runs
# before every role that declares an argument spec. It is no task of the
# playbook, so a run reports it only when it fails, which is why nothing of
# the role ran.
ARGUMENT_CHECK = "ansible.builtin.validate_argument_spec"

# Shapes a secret has whoever wrote it: a private key, from its header to its
# footer or the end of a text cut short, and a value given under a name that
# says it is one (``password=...``, ``"token": "..."``).
_SHAPES = re.compile(rf"{PRIVATE_KEY}|(?i:(?P<name>\b\w*(?:{NAMES})\w*['\"]?\s*[:=]\s*['\"]?))[^\s'\",}}]+")
# A learned value shorter than this is not struck: a short word would strike
# ordinary text.
_SHORTEST_SECRET = 6


@dataclass(frozen=True, slots=True)
class Event:
    host: str
    task: str
    outcome: str
    message: str
    # Each warning in Ansible's result, each in one line: a fact beside the
    # outcome, which stays what the task did.
    warnings: tuple[str, ...] = ()
    # The task's message as JSON when it said data rather than words (a
    # debug of a variable), which ``message`` then leaves empty.
    data: str = ""
    # The play's host, when the task acted on the other machine ``host``
    # names: its start stands under the play's host (``Tasks``).
    play_host: str = ""

    def as_report(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "task": self.task,
            "outcome": self.outcome,
            "message": self.message,
            "warnings": list(self.warnings),
            "data": self.data,
        }


def learned(parameters: Mapping[str, Any]) -> frozenset[str]:
    """The values of a run's parameters given under a name that says they are
    secret, at any depth, which the worker strikes wherever they appear."""

    found: set[str] = set()

    def walk(node: Any, *, named: bool) -> None:
        if isinstance(node, str) and named and len(node) >= _SHORTEST_SECRET:
            found.add(node)
        elif isinstance(node, Mapping):
            for key, child in node.items():
                walk(child, named=named or NAMED.search(str(key)) is not None)
        elif isinstance(node, list):
            for child in node:
                walk(child, named=named)

    walk(parameters, named=False)
    return frozenset(found)


def strike(text: str, secrets: Collection[str] = ()) -> str:
    """``text`` with every secret shape and every one of ``secrets`` struck."""

    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _SHAPES.sub(lambda found: (found.group("name") or "") + REDACTED, text)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _acted_on(play_host: str, result: Mapping[str, Any], said: Any, logins: Mapping[str, Target]) -> str:
    """The machine a task acted on (``_DELEGATED``): the one it was delegated
    to, or else the one login of ``logins`` its message names, else the play's host."""

    delegated = result.get(_DELEGATED)
    if isinstance(delegated, Mapping) and isinstance(found := delegated.get("ansible_delegated_host"), str) and found:
        return found
    named = _SSH_NAMED.search(said) if isinstance(said, str) else None
    if named is None:
        return play_host
    host, port, user = named["host"] or named["at"], named["port"], named["user"]
    reached = [
        machine
        for machine, target in logins.items()
        if target.host == host and (port is None or int(port) == target.port) and user in (None, target.user)
    ]
    return reached[0] if len(reached) == 1 else play_host


def from_ansible(event: Mapping[str, Any], logins: Mapping[str, Target], secrets: Collection[str] = ()) -> Event | None:
    """The outcome one ansible-runner event reports, ``STARTED`` for a task it
    begins on a machine, or None for an event that is neither; a task's
    machine is the one of ``logins`` it acted on (``_acted_on``)."""

    outcome = _OUTCOMES.get(str(event.get("event", "")))
    data = event.get("event_data")
    if outcome is None or not isinstance(data, Mapping):
        return None
    if data.get("resolved_action") == ARGUMENT_CHECK and outcome != "failed":
        return None
    # A task's start carries no result, so it says nothing.
    result = data.get("res")
    result = result if isinstance(result, Mapping) else {}
    if outcome == "ok" and result.get("changed") is True:
        outcome = "changed"
    warned = result.get("warnings")
    warnings = [each for each in warned if isinstance(each, str)][:WARNINGS_LIMIT] if isinstance(warned, list) else []
    # "censored" is Ansible's own stand-in for the result of a task marked no_log.
    hidden = "censored" in result
    said = result.get("msg", "")
    if outcome == "unreachable" and isinstance(said, str) and _KEY_REFUSED in said:
        outcome = LOGIN_REFUSED
    message = HIDDEN if hidden else strike(_one_line(said), secrets) if isinstance(said, str) else ""
    returned = "" if hidden or isinstance(said, str) else strike(json.dumps(said, sort_keys=True, default=str), secrets)
    play_host = _clip(strike(_one_line(data.get("host", "")), secrets), HOST_LIMIT)
    host = _clip(strike(_one_line(_acted_on(play_host, result, said, logins)), secrets), HOST_LIMIT)
    task = strike(_one_line(data.get("task", "")), secrets)
    return Event(
        host,
        _clip(task, TASK_LIMIT),
        outcome,
        _clip(message, MESSAGE_LIMIT),
        () if hidden else tuple(_clip(strike(_one_line(each), secrets), MESSAGE_LIMIT) for each in warnings),
        _clip(returned, MESSAGE_LIMIT),
        play_host if host != play_host else "",
    )


# How ansible-core 2.22 begins a line it prints as an error
# (``ansible/utils/display.py``, ``Display.error``), and the line after it
# that says where the error is, as ``<path>:<line>:<column>``.
ERROR = "[ERROR]: "
ORIGIN = "Origin: "
# A terminal's color code, which Ansible wraps an error line in.
_COLOR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _printed(event: Mapping[str, Any]) -> str | None:
    """The line Ansible printed outside any task, as ansible-runner 2.4.3
    delivers one: a ``verbose`` event whose ``stdout`` is that line
    (``ansible_runner/utils/__init__.py``, ``OutputEventFilter._emit_event``),
    color stripped; None for any other event."""

    if event.get("event") != "verbose":
        return None
    return _one_line(_COLOR.sub("", str(event.get("stdout", ""))))


class Stopped:
    """Why Ansible stopped a run before any task ended: the first error line it
    printed, with the project file and line it named.

    The one event read from stdout, struck and clipped as a task's message is,
    and a path outside the project is never said.
    """

    def __init__(self, project_dir: PurePath, secrets: Collection[str] = ()) -> None:
        self._project_dir = project_dir
        self._secrets = secrets
        self._error = ""
        self._where = ""
        self._next = False

    def read(self, event: Mapping[str, Any]) -> None:
        line = _printed(event)
        if line is None:
            return
        if not self._error:
            if line.startswith(ERROR):
                self._error = line.removeprefix(ERROR)
                self._next = True
            return
        if self._next:
            self._next = False
            if line.startswith(ORIGIN):
                self._where = self._within(line.removeprefix(ORIGIN))

    def _within(self, origin: str) -> str:
        path, _, place = origin.rpartition(":")
        path, _, line = path.rpartition(":")
        if not (line.isdigit() and place.isdigit()):
            return ""
        try:
            relative = PurePath(path).relative_to(self._project_dir)
        except ValueError:
            return ""
        if ".." in relative.parts:
            return ""
        return f"{relative.as_posix()}:{line}:{place}"

    @property
    def message(self) -> str | None:
        if not self._error:
            return None
        said = f"{self._where}: {self._error}" if self._where else self._error
        return _clip(strike(said, self._secrets), MESSAGE_LIMIT)


# The stats a playbook states with ``ansible.builtin.set_stats`` that a report
# carries: its result, and its readings and preview (``RunStated``).
RESULT_STAT = "result"
READINGS_STAT = "readings"
PREVIEW_STAT = "preview"

# The bridge contract's RunStated bounds: the compact JSON of all of it, the
# records of one machine and kind (and the lines of one machine's preview),
# every text in it and a kind's name.
STATED_BYTES = 65536
RECORD_LIMIT = 200
TEXT_LIMIT = 500
KIND_LIMIT = 100

# Why a part of what a playbook stated is not reported, in the words its
# report says it in. A part is one machine's records of one kind, one
# machine's preview, or everything a stat held for a machine the run is not on.
ELSEWHERE = "for a machine it was not run on"
PAST_BOUNDS = "past the bridge's bounds"
MISSHAPEN = "not shaped as a reading or a preview"


@dataclass(frozen=True, slots=True)
class Stated:
    """What a playbook stated as its run ended: its result in a line, its
    readings (``{machine: {kind: [record]}}``) and preview (``{machine:
    [line]}``) on the run's machines alone, and how many parts were left out
    and why."""

    result: str | None
    readings: dict[str, dict[str, list[Any]]]
    preview: dict[str, list[str]]
    left_out: dict[str, int]

    def as_report(self) -> dict[str, Any]:
        """The report's ``stated``: each stat that holds anything."""

        said = {READINGS_STAT: self.readings, PREVIEW_STAT: self.preview}
        return {name: value for name, value in said.items() if value}


def struck_all(node: Any, secrets: Collection[str]) -> Any:
    """``node`` with ``secrets`` struck from every string in it, at any depth."""

    if isinstance(node, str):
        return strike(node, secrets)
    if isinstance(node, Mapping):
        return {key: struck_all(value, secrets) for key, value in node.items()}
    if isinstance(node, list):
        return [struck_all(value, secrets) for value in node]
    return node


def stated_bytes(stated: Mapping[str, Any]) -> int:
    """How many bytes ``stated`` is as the contract measures it: compact JSON in UTF-8."""

    return len(json.dumps(stated, separators=(",", ":"), ensure_ascii=False).encode())


def _texts_within(node: Any) -> bool:
    """Whether every text in ``node``, a member's name or a value, is within ``TEXT_LIMIT``."""

    if isinstance(node, str):
        return len(node) <= TEXT_LIMIT
    if isinstance(node, Mapping):
        return all(isinstance(key, str) and len(key) <= TEXT_LIMIT and _texts_within(v) for key, v in node.items())
    if isinstance(node, list):
        return all(_texts_within(value) for value in node)
    return True


class _Parts:
    """The parts of what a playbook stated a report carries, each kept whole or
    left out whole: a part past a bound is never cut down, since a reading cut
    short would say something false."""

    def __init__(self, hosts: Collection[str], secrets: Collection[str]) -> None:
        self._hosts = hosts
        self._secrets = secrets
        self.left_out: dict[str, int] = {}

    def leave_out(self, why: str, parts: int = 1) -> None:
        if parts:
            self.left_out[why] = self.left_out.get(why, 0) + parts

    def by_machine(self, stat: Any) -> dict[str, Any]:
        """A stat's value on each of the run's machines; any other machine's left out."""

        if stat is None:
            return {}
        if not isinstance(stat, Mapping):
            self.leave_out(MISSHAPEN)
            return {}
        mine: dict[str, Any] = {}
        for machine, value in stat.items():
            if machine in self._hosts:
                mine[machine] = value
            else:
                self.leave_out(ELSEWHERE)
        return mine

    def kept(self, values: Any, shaped: Callable[[Any], bool]) -> list[Any] | None:
        """``values`` struck of secrets, or None when it is left out."""

        if not isinstance(values, list) or not all(shaped(value) for value in values):
            self.leave_out(MISSHAPEN)
            return None
        struck: list[Any] = struck_all(values, self._secrets)
        if len(struck) > RECORD_LIMIT or not _texts_within(struck):
            self.leave_out(PAST_BOUNDS)
            return None
        return struck

    def readings(self, stat: Any) -> dict[str, dict[str, list[Any]]]:
        found: dict[str, dict[str, list[Any]]] = {}
        for machine, kinds in self.by_machine(stat).items():
            if not isinstance(kinds, Mapping):
                self.leave_out(MISSHAPEN)
                continue
            for kind, records in kinds.items():
                if len(kind) > KIND_LIMIT:
                    self.leave_out(PAST_BOUNDS)
                    continue
                kept = self.kept(records, lambda record: isinstance(record, Mapping))
                if kept is not None:
                    found.setdefault(machine, {})[kind] = kept
        return found

    def preview(self, stat: Any) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for machine, lines in self.by_machine(stat).items():
            kept = self.kept(lines, lambda line: isinstance(line, str))
            if kept is not None:
                found[machine] = kept
        return found


def stated(event: Mapping[str, Any], hosts: Collection[str] = (), secrets: Collection[str] = ()) -> Stated | None:
    """What a playbook stated as it ended, from the ``playbook_on_stats`` event, or None for any other event.

    Only ``result``, ``readings`` and ``preview`` are read. A machine outside
    the run's ``hosts``, a misshapen part or one past ``RunStated``'s bounds is
    left out, and what is kept is struck of secrets.
    """

    data = event.get("event_data")
    if event.get("event") != "playbook_on_stats" or not isinstance(data, Mapping):
        return None
    artifact = data.get("artifact_data")
    artifact = artifact if isinstance(artifact, Mapping) else {}
    parts = _Parts(hosts, secrets)
    readings = parts.readings(artifact.get(READINGS_STAT))
    preview = parts.preview(artifact.get(PREVIEW_STAT))
    found = Stated(_result(artifact.get(RESULT_STAT), secrets), readings, preview, parts.left_out)
    if stated_bytes(found.as_report()) <= STATED_BYTES:
        return found
    parts.leave_out(PAST_BOUNDS, sum(map(len, readings.values())) + len(preview))
    return Stated(found.result, {}, {}, parts.left_out)


def _result(result: Any, secrets: Collection[str]) -> str | None:
    """A playbook's ``result`` in one line; a result keyed by machine, as a
    playbook on several sets it, is said machine by machine."""

    if isinstance(result, Mapping):
        said = (
            [str(value) for value in result.values()]
            if len(result) == 1
            else [f"{host}: {value}" for host, value in sorted(result.items())]
        )
        result = "; ".join(said)
    if result is None or not _one_line(result):
        return None
    return _clip(strike(_one_line(result), secrets), MESSAGE_LIMIT)


# The tasks a run's progress keeps first when it has more than it can carry:
# what is under way, and what changed a machine or went wrong; and any that warned.
_KEPT_FIRST = frozenset({STARTED, "changed", "failed", "unreachable", LOGIN_REFUSED})


class Tasks:
    """A run's tasks so far, as HQ is told them: a task's outcome takes the
    place of its start on the same machine, so a task still under way is one
    whose start stands. ``changed`` says whether HQ has yet to hear the latest."""

    def __init__(self) -> None:
        self._events: list[Event] = []
        self.changed = False

    def add(self, event: Event) -> None:
        self.changed = True
        for index in range(len(self._events) - 1, -1, -1):
            held = self._events[index]
            if held.outcome == STARTED and (held.host, held.task) == (event.play_host or event.host, event.task):
                self._events[index] = event
                return
        self._events.append(event)

    @property
    def every(self) -> tuple[Event, ...]:
        return tuple(self._events)

    def progress(self) -> dict[str, Any]:
        """A renewal's body (``RunProgress``): the tasks so far held to its
        bounds once HQ has yet to hear them, else nothing; marks them heard."""

        if not self.changed:
            return {}
        self.changed = False
        return {"events": [event.as_report() for event in bounded(self._events)[0]]}


def bounded(events: Iterable[Event]) -> tuple[list[Event], int]:
    """At most ``EVENT_LIMIT`` of ``events``, in order, keeping what changed or
    failed ahead of what was fine or skipped, and how many were left out."""

    every = list(events)
    if len(every) <= EVENT_LIMIT:
        return every, 0
    ranked = sorted(
        range(len(every)),
        key=lambda index: (every[index].outcome not in _KEPT_FIRST and not every[index].warnings, index),
    )
    kept = sorted(ranked[:EVENT_LIMIT])
    return [every[index] for index in kept], len(every) - EVENT_LIMIT
