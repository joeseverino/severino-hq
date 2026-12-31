"""A run's task outcomes, struck of secrets and held to the bridge's bounds, and what its playbook stated.

An event takes six fields of what Ansible said, never its whole result, so
what a module returned beside its message and its warnings never leaves the
worker, and no program's output does. A task that polls with ``until:`` stands as started
until it ends, and a pass that goes again is an event only where it read a
systemd unit that says how far it is (``_unit_line``). The worker strikes each
event whole (``struck_event``) before anything here reads it, of what it alone
knows to be secret; HQ strikes known credential shapes again at the bridge.
"""

import json
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from hq_bridge.secret_words import NAMED, NAMES, PRIVATE_KEY

from . import contract
from .connections import Target

# The bridge contract's RunEvent bounds, and its report's.
HOST_LIMIT = contract.limit("RunEvent", "properties", "host", "maxLength")
TASK_LIMIT = contract.limit("RunEvent", "properties", "task", "maxLength")
MESSAGE_LIMIT = contract.limit("RunEvent", "properties", "message", "maxLength")
WARNINGS_LIMIT = contract.limit("RunEvent", "properties", "warnings", "maxItems")
EVENT_LIMIT = contract.limit("RunProgress", "properties", "events", "maxItems")

REDACTED = "[redacted]"
HIDDEN = "The task's output is hidden (no_log)."

# A task under way on a machine, until its outcome takes its place (``Tasks``).
STARTED = "started"
# Ansible's host events, by the outcome each reports.
_OUTCOMES = {
    "runner_on_start": STARTED,
    "runner_retry": STARTED,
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
# says it is one (``password=...``, ``"token": "..."``). A step's heading opens
# with its role and `` : `` (``TASK [role : name]``, ``Task.get_name``), which
# gives no value whatever the role is named.
_STEP = "TASK ["
_SHAPES = re.compile(
    r"(?P<opens>(?m:^)(?:TASK|RUNNING HANDLER) \[\S+ : )"
    rf"|{PRIVATE_KEY}|(?i:(?P<name>\b\w*(?:{NAMES})\w*['\"]?\s*[:=]\s*['\"]?))[^\s'\",}}]+"
)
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
            **({"ran_for": self.play_host} if self.play_host else {}),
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


def _known_struck(text: str, secrets: Collection[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def strike(text: str, secrets: Collection[str] = ()) -> str:
    """``text`` with every secret shape and every one of ``secrets`` struck."""

    text = _known_struck(text, secrets)
    return _SHAPES.sub(lambda found: found["opens"] or (found["name"] or "") + REDACTED, text)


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


def _unit_line(result: Mapping[str, Any]) -> str:
    """The line a systemd unit wrote about its own state for people to read
    (``STATUS=``, sd_notify(3)), from the properties
    ``ansible.builtin.systemd_service`` returns as ``status``; "" for a unit
    that says none and for any other result. No other property is read: a
    unit systemd dropped as it ended answers defaults, ``Result=success`` too."""

    unit = result.get("status")
    line = unit.get("StatusText") if isinstance(unit, Mapping) else None
    return _one_line(line) if isinstance(line, str) else ""


def from_ansible(event: Mapping[str, Any], logins: Mapping[str, Target]) -> Event | None:
    """The outcome one ansible-runner event reports, ``STARTED`` for a task it
    begins on a machine or polls again with a unit's line to say, or None for
    any other event; a task's machine is the one of ``logins`` it acted on (``_acted_on``)."""

    outcome = _OUTCOMES.get(str(event.get("event", "")))
    data = event.get("event_data")
    if outcome is None or not isinstance(data, Mapping):
        return None
    if data.get("resolved_action") == ARGUMENT_CHECK and outcome != "failed":
        return None
    # A task's start carries no result, so it says nothing.
    result = data.get("res")
    result = result if isinstance(result, Mapping) else {}
    if event["event"] == "runner_retry":
        if not (line := _unit_line(result)):
            return None
        result = {"msg": line}
    if outcome == "ok" and result.get("changed") is True:
        outcome = "changed"
    warned = result.get("warnings")
    warnings = [each for each in warned if isinstance(each, str)][:WARNINGS_LIMIT] if isinstance(warned, list) else []
    # "censored" is Ansible's own stand-in for the result of a task marked no_log.
    hidden = "censored" in result
    said = result.get("msg", "")
    if outcome == "unreachable" and isinstance(said, str) and _KEY_REFUSED in said:
        outcome = LOGIN_REFUSED
    message = HIDDEN if hidden else _one_line(said) if isinstance(said, str) else ""
    returned = "" if hidden or isinstance(said, str) else json.dumps(said, sort_keys=True, default=str)
    play_host = _clip(_one_line(data.get("host", "")), HOST_LIMIT)
    # A task under way stands under the play's host, where its outcome finds it (``Tasks.add``).
    acted_on = play_host if outcome == STARTED else _acted_on(play_host, result, said, logins)
    host = _clip(_one_line(acted_on), HOST_LIMIT)
    task = _one_line(data.get("task", ""))
    return Event(
        host,
        _clip(task, TASK_LIMIT),
        outcome,
        _clip(message, MESSAGE_LIMIT),
        () if hidden else tuple(_clip(_one_line(each), MESSAGE_LIMIT) for each in warnings),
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

    The one event read from stdout, clipped as a task's message is, and a
    path outside the project is never said.
    """

    def __init__(self, project_dir: PurePath) -> None:
        self._project_dir = project_dir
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
        return _clip(said, MESSAGE_LIMIT)


# The stats a playbook states with ``ansible.builtin.set_stats`` that a report
# carries: its result, and its readings (``RunStated``).
RESULT_STAT = "result"
READINGS_STAT = "readings"

# The bridge contract's RunStated bounds: the compact JSON of all of it, the
# records of one machine and kind, every text in it and a kind's name.
STATED_BYTES = contract.limit("StatedBytes", "maxLength")
RECORD_LIMIT = contract.limit(
    "RunStated", "properties", "readings", "additionalProperties", "additionalProperties", "maxItems"
)
TEXT_LIMIT = contract.limit("StatedText", "maxLength")
KIND_LIMIT = contract.limit("StatedKind", "maxLength")

# Why a part of what a playbook stated or wrote is not reported, in the words
# its report says it in. A part is one machine's records of one kind,
# everything a stat held for a machine the run is not on, or one file of what
# it changes (``preview``).
ELSEWHERE = "for a machine it was not run on"
PAST_BOUNDS = "past the bridge's bounds"
MISSHAPEN = "not shaped as a reading"


@dataclass(frozen=True, slots=True)
class Stated:
    """What a playbook stated as its run ended: its result in a line, its
    readings (``{machine: {kind: [record]}}``) on the run's machines alone,
    and how many parts were left out and why."""

    result: str | None
    readings: dict[str, dict[str, list[Any]]]
    left_out: dict[str, int]

    def as_report(self) -> dict[str, Any]:
        """The report's ``stated``: its readings, if any."""

        return {READINGS_STAT: self.readings} if self.readings else {}


def struck_all(node: Any, secrets: Collection[str]) -> Any:
    """``node`` struck (``strike``) in every string and number at any depth, a
    member's name too, and a string under a name that says it is secret struck
    whole. A number is struck as its text, since a digit-only secret a
    playbook prints as JSON arrives as one."""

    if isinstance(node, str | int | float) and not isinstance(node, bool):
        return node if (struck := strike(str(node), secrets)) == str(node) else struck
    if isinstance(node, Mapping):
        return {
            strike(str(key), secrets): REDACTED
            if isinstance(value, str) and NAMED.search(str(key))
            else struck_all(value, secrets)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [struck_all(value, secrets) for value in node]
    return node


def struck_event(event: Mapping[str, Any], secrets: Collection[str]) -> Mapping[str, Any]:
    """``event`` struck (``struck_all``). Its task's name is struck as its
    heading is (``_SHAPES``), and one its file holds word for word keeps every
    word, since no shape in it is a value a run gave. A name a run filled in,
    which Ansible templates (``plugins/strategy/linear.py``), is struck as any
    other text."""

    struck: dict[str, Any] = struck_all(event, secrets)
    data = event.get("event_data")
    if not isinstance(data, Mapping) or not isinstance(task := data.get("task"), str) or strike(task) == task:
        return struck
    heading = _STEP if data.get("role") else ""
    name = task.partition(" : ")[2] if heading else task
    written = name in _source(str(data.get("task_path")))
    task = _known_struck(task, secrets) if written else strike(heading + task, secrets).removeprefix(heading)
    return {**struck, "event_data": {**struck["event_data"], "task": task}}


def _source(task_path: str) -> str:
    """The text of the file a task is in, by its ``<file>:<line>``; "" for one not read."""

    try:
        return Path(task_path.rpartition(":")[0]).read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return ""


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

    def __init__(self, hosts: Collection[str]) -> None:
        self._hosts = hosts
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

    def kept(self, records: Any) -> list[Any] | None:
        """``records``, or None when they are left out."""

        if not isinstance(records, list) or not all(isinstance(record, Mapping) for record in records):
            self.leave_out(MISSHAPEN)
            return None
        if len(records) > RECORD_LIMIT or not _texts_within(records):
            self.leave_out(PAST_BOUNDS)
            return None
        return records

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
                kept = self.kept(records)
                if kept is not None:
                    found.setdefault(machine, {})[kind] = kept
        return found


def stated(event: Mapping[str, Any], hosts: Collection[str] = ()) -> Stated | None:
    """What a playbook stated as it ended, from the ``playbook_on_stats`` event, or None for any other event.

    Only ``result`` and ``readings`` are read. A machine outside
    the run's ``hosts``, a misshapen part or one past ``RunStated``'s bounds is
    left out.
    """

    data = event.get("event_data")
    if event.get("event") != "playbook_on_stats" or not isinstance(data, Mapping):
        return None
    artifact = data.get("artifact_data")
    artifact = artifact if isinstance(artifact, Mapping) else {}
    parts = _Parts(hosts)
    readings = parts.readings(artifact.get(READINGS_STAT))
    found = Stated(_result(artifact.get(RESULT_STAT)), readings, parts.left_out)
    if stated_bytes(found.as_report()) <= STATED_BYTES:
        return found
    parts.leave_out(PAST_BOUNDS, sum(map(len, readings.values())))
    return Stated(found.result, {}, parts.left_out)


def _result(result: Any) -> str | None:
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
    return _clip(_one_line(result), MESSAGE_LIMIT)


# The tasks a run's progress keeps first when it has more than it can carry:
# what is under way, and what changed a machine or went wrong; and any that warned.
_KEPT_FIRST = frozenset({STARTED, "changed", "failed", "unreachable", LOGIN_REFUSED})


class Tasks:
    """A run's tasks so far, as HQ is told them: a task's outcome takes the
    place of its start on the same machine, as each new line of a unit it polls
    does, so a task still under way is one whose start stands. ``changed`` says whether HQ has yet to hear the latest."""

    def __init__(self) -> None:
        self._events: list[Event] = []
        self.changed = False

    def add(self, event: Event) -> None:
        for index in range(len(self._events) - 1, -1, -1):
            held = self._events[index]
            if held.outcome == STARTED and (held.host, held.task) == (event.play_host or event.host, event.task):
                # A poll that read the same line again is nothing new to tell.
                self.changed = self.changed or event != held
                self._events[index] = event
                return
        self.changed = True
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
