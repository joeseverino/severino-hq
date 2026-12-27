"""What a run's playbook wrote of what it changes on one machine
(``OperationHost.preview``), read by the headers Ansible's default output
prints: its plays, the steps of each (a task, a handler) that changed
something or failed, with the machines their lines name and what each did
there (``Touch``), and what the run wrote around them."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal

from .run_evidence import TaskOutcome

# A header line: what it begins, and its name in the brackets.
_HEADER = re.compile(r"^(?P<kind>PLAY|TASK|RUNNING HANDLER) \[(?P<name>.*)\]|^(?P<recap>PLAY RECAP)\b")
# A role's task, which Ansible names by the role, then its own name.
_OF_A_ROLE = re.compile(r"^\S+ : (?=\S)")
# How a task that changed something or failed ended on a host, as the line that
# says it begins: a delegated task's names the machine it ran on after the one
# it ran for.
_SAID = re.compile(r"^(?P<word>changed|failed|fatal): \[(?:(?P<ran_for>[^\]\s]+) -> )?(?P<machine>[^\]\s(]+)")
# Which outcome a step with several says, the worst first.
_WORST = (TaskOutcome.UNREACHABLE, TaskOutcome.FAILED, TaskOutcome.CHANGED)
# The two lines that open a diff, each naming its file where Ansible knows it, and what a
# module says beside the name of the part it changes ("/etc/example (content)").
_BEFORE = re.compile(r"^--- before(?:: (?P<path>/.*?))?(?: \((?:content|file attributes)\))?$")
_AFTER = re.compile(r"^\+\+\+ after(?:: (?P<path>/.*?))?(?: \((?:content|file attributes)\))?$")
# A file's own diff, which names it in its body and says whether it is there.
_OF_PATH = re.compile(r'^[ +-] {4}"path": "(?P<path>/.+?)",?$')
_STANDS = re.compile(r'^(?P<side>[+-]) {4}"state": "(?P<state>\w+)",?$')
_NOTHING = "/dev/null"

type Verb = Literal["adds", "changes", "removes", "runs"]


def _trimmed(lines: Iterable[str]) -> tuple[str, ...]:
    """``lines`` without the blank ones at their edges."""

    kept = list(lines)
    said = [at for at, line in enumerate(kept) if line.strip()]
    return tuple(kept[said[0] : said[-1] + 1]) if said else ()


@dataclass(frozen=True, slots=True)
class Touch:
    """One thing a step did on ``machine``: the file it adds, changes or
    removes, by its path, or the step itself, which it ``runs``, where the
    diff names no file. Never what a file holds."""

    machine: str
    verb: Verb
    what: str


def _files(lines: tuple[str, ...]) -> Iterator[tuple[Verb, str]]:
    """Each file the diffs in ``lines`` name, and what is done to it. A new
    file is named only where its diff names it: that of a copy or a template
    names what it was made from."""

    opens = [at for at, (one, two) in enumerate(pairwise(lines)) if _BEFORE.match(one) and _AFTER.match(two)]
    for at, end in pairwise((*opens, len(lines))):
        before, after = _BEFORE.match(lines[at]), _AFTER.match(lines[at + 1])
        was, now = (found["path"] if found else None for found in (before, after))
        if was is None and now is None:
            body = lines[at + 2 : end]
            path = next((found["path"] for line in body if (found := _OF_PATH.match(line))), "")
            stands = {found["side"]: found["state"] for line in body if (found := _STANDS.match(line))}
            if path:
                absent = [side for side, state in stands.items() if state == "absent"]
                yield ("removes" if "+" in absent else "adds" if "-" in absent else "changes"), path
        elif was == _NOTHING and now is not None:
            yield "adds", now
        elif was is not None:
            yield ("removes" if now == _NOTHING else "changes"), was


@dataclass(frozen=True, slots=True)
class Step:
    """One task or handler of a play: its header as Ansible wrote it, all it
    wrote, which machines its lines say it changed or failed on, those it ran
    for, which a delegated one is not on, and what it did on each."""

    header: str
    named: str
    text: str
    went: dict[TaskOutcome, tuple[str, ...]]
    ran_for: frozenset[str]
    touches: tuple[Touch, ...] = ()

    @classmethod
    def of(cls, header: str, named: str, lines: tuple[str, ...]) -> Step:
        went: dict[TaskOutcome, set[str]] = {}
        ran_for = set()
        touches: dict[Touch, None] = {}
        began = 0
        for at, line in enumerate(lines):
            if (said := _SAID.match(line)) is not None:
                unreachable = "UNREACHABLE!" in line
                worst = TaskOutcome.UNREACHABLE if unreachable else TaskOutcome.FAILED
                went.setdefault(TaskOutcome.CHANGED if said["word"] == "changed" else worst, set()).add(said["machine"])
                ran_for.add(said["ran_for"] or said["machine"])
                if said["word"] == "changed":
                    # The diffs above the line are of the item it says changed.
                    found = tuple(_files(lines[began:at])) or (("runs", _OF_A_ROLE.sub("", named)),)
                    touches |= dict.fromkeys(Touch(said["machine"], verb, what) for verb, what in found)
                began = at + 1
        ended = {outcome: tuple(sorted(machines)) for outcome, machines in went.items()}
        return cls(header, named, "\n".join((header, *lines)), ended, frozenset(ran_for), tuple(touches))

    @property
    def name(self) -> str:
        """Its own name, without the role its header names it by."""

        return _OF_A_ROLE.sub("", self.named)

    @property
    def outcome(self) -> TaskOutcome:
        """How it went, the worst its lines say."""

        return next(outcome for outcome in _WORST if outcome in self.went)

    @property
    def changes(self) -> bool:
        return TaskOutcome.CHANGED in self.went

    @property
    def machines(self) -> tuple[str, ...]:
        """The machines it went so on (``outcome``)."""

        return self.went[self.outcome]

    def joined(self, other: Step) -> Step:
        """It and the same task as another machine reached it, as one."""

        went = {
            outcome: tuple(sorted({*self.went.get(outcome, ()), *other.went.get(outcome, ())}))
            for outcome in self.went | other.went
        }
        return Step(
            self.header,
            self.named,
            f"{self.text}\n\n{other.text}",
            went,
            self.ran_for | other.ran_for,
            tuple(dict.fromkeys((*self.touches, *other.touches))),
        )


@dataclass(frozen=True, slots=True)
class Play:
    """One play and its steps, in order; ``name`` is empty for steps under no play's header."""

    name: str
    steps: tuple[Step, ...]

    @property
    def machines(self) -> tuple[str, ...]:
        """The machines every step of it that changes something changes, or none where they differ."""

        changed = {step.went[TaskOutcome.CHANGED] for step in self.steps if step.changes}
        return changed.pop() if len(changed) == 1 else ()


def _together(steps: Iterable[Step]) -> tuple[Step, ...]:
    """A play's steps, a task its machines reached apart one step at its first
    place (``strategy: free`` prints its header again for each). Printed again
    for a machine it ran for already, it ran again, a step of its own."""

    found: list[Step] = []
    for step in steps:
        same = (at for at, each in enumerate(found) if each.header == step.header and not each.ran_for & step.ran_for)
        if (at := next(same, None)) is None:
            found.append(step)
        else:
            found[at] = found[at].joined(step)
    return tuple(found)


@dataclass(frozen=True, slots=True)
class MachinePreview:
    """One machine's preview, as the ``runs`` read says it: its plays that
    changed something or failed, the rest it wrote, whole and in order, each
    play's under its header, and its recap."""

    lines: tuple[str, ...]
    plays: tuple[Play, ...] = field(init=False)
    around: str = field(init=False)
    recap: str = field(init=False)

    def __post_init__(self) -> None:
        plays: list[tuple[str, list[Step]]] = [("", [])]
        around: list[str] = []
        recap = ""
        # The header of the play being read, until something else of it is kept around.
        under = ""

        def keep(*wrote: str) -> None:
            nonlocal under
            around.append("\n".join((under, *wrote) if under else wrote))
            under = ""

        for header, held in self._cut():
            found, lines = _HEADER.match(header), _trimmed(held)
            if found is not None and found["recap"]:
                recap = "\n".join(lines)
            elif found is not None and found["kind"] != "PLAY":
                step = Step.of(found[0], found["name"].strip() or found["kind"], lines)
                if step.went:
                    plays[-1][1].append(step)
                else:
                    keep(step.text)
            else:
                if found is not None:
                    plays.append((found["name"].strip(), []))
                    under = found[0]
                if lines:
                    keep(*lines)
        object.__setattr__(self, "plays", tuple(Play(name, _together(steps)) for name, steps in plays if steps))
        object.__setattr__(self, "around", "\n\n".join(around))
        object.__setattr__(self, "recap", recap)

    def _cut(self) -> list[tuple[str, list[str]]]:
        """Each header with the lines after it, the lines before the first under none."""

        cut: list[tuple[str, list[str]]] = [("", [])]
        for line in self.lines:
            if _HEADER.match(line):
                cut.append((line, []))
            else:
                cut[-1][1].append(line)
        return cut

    @property
    def steps(self) -> tuple[Step, ...]:
        return tuple(step for play in self.plays for step in play.steps)

    @property
    def touches(self) -> tuple[Touch, ...]:
        """What its steps did, in order, each file once however many steps touch it."""

        found: dict[tuple[str, str], Touch] = {}
        for step in self.steps:
            for each in step.touches:
                found.setdefault((each.machine, each.what), each)
        return tuple(found.values())

    @property
    def machines(self) -> frozenset[str]:
        """Every machine a step of it changed or failed on."""

        return frozenset(machine for step in self.steps for went in step.went.values() for machine in went)
