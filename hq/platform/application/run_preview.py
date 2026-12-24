"""What a run's playbook wrote of what it changes on one machine
(``OperationHost.preview``), folded per task as AWX folds a job's output:
at each header Ansible's default output prints (a play, a task, a handler,
the recap), each part named and toned by what its lines say happened."""

import re
from dataclasses import dataclass

from .run_evidence import TaskOutcome

# A header line: what it begins, and its name in the brackets.
_HEADER = re.compile(r"^(?P<kind>PLAY|TASK|RUNNING HANDLER) \[(?P<name>.*)\]|^(?P<recap>PLAY RECAP)\b")
# How a task ended on a host, as the line that says it begins.
_SAID = re.compile(r"^(?P<word>ok|changed|skipping|failed|fatal): \[")
_OUTCOMES = {
    "ok": TaskOutcome.OK,
    "changed": TaskOutcome.CHANGED,
    "skipping": TaskOutcome.SKIPPED,
    "failed": TaskOutcome.FAILED,
    "fatal": TaskOutcome.FAILED,
}
# Which outcome a part with several says, the worst first.
_WORST = (TaskOutcome.UNREACHABLE, TaskOutcome.FAILED, TaskOutcome.CHANGED, TaskOutcome.OK, TaskOutcome.SKIPPED)


@dataclass(frozen=True, slots=True)
class Part:
    """One header's lines, or the lines before the first (``name`` empty)."""

    name: str
    lines: tuple[str, ...]

    @property
    def outcome(self) -> TaskOutcome | None:
        """What its lines say happened, the worst of them; None when they say nothing."""

        said = set()
        for line in self.lines:
            if (found := _SAID.match(line)) is not None:
                said.add(TaskOutcome.UNREACHABLE if "UNREACHABLE!" in line else _OUTCOMES[found["word"]])
        return next((outcome for outcome in _WORST if outcome in said), None)


@dataclass(frozen=True, slots=True)
class MachinePreview:
    """One machine's preview, as the ``runs`` read says it, and its parts."""

    host: str
    lines: tuple[str, ...]

    @property
    def parts(self) -> tuple[Part, ...]:
        """Its lines cut at each header, each part without the blank lines at its edges."""

        found: list[Part] = []
        name = ""
        lines: list[str] = []

        def close() -> None:
            while lines and not lines[-1].strip():
                lines.pop()
            first = next((index for index, line in enumerate(lines) if line.strip()), len(lines))
            if name or first < len(lines):
                found.append(Part(name, tuple(lines[first:])))

        for line in self.lines:
            if (header := _HEADER.match(line)) is None:
                lines.append(line)
                continue
            close()
            name, lines = "Recap" if header["recap"] else header["name"].strip() or header["kind"], []
        close()
        return tuple(found)
