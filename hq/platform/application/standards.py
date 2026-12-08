"""A standard something is held to, and how one thing measures against it.

One primitive for every standard HQ keeps (HQ's own, a repository's access and
settings, how a container is run), so each check says why it matters and how
to fix it. "Cannot read" is never "not met", and a check a subject's job
requires it to fail, declared or derived with the reason, is "by design" and never a gap.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Self

from .labels import Listed, dotted
from .tone import Phrase, Tone, Toned
from .ui import counted, ended
lazy from . import dashboard
lazy from .cadence import ControllerSweepCommand
lazy from .findings.model import Finding
lazy from .findings.standard import worded

if TYPE_CHECKING:
    from .findings.steps import Do


class Standing(Toned):
    """Where one check stands: every word a page says of it is a view of this.
    Its tone is a rung of a check ladder's: a check that cannot be read is one
    to look at, never a fault."""

    MET = "met", Tone.GOOD
    UNMET = "unmet", Tone.SERIOUS
    UNAVAILABLE = "unavailable", Tone.ATTENTION


# A result, not a standing: a check failed on purpose, for a declared reason.
INTENDED = "intended"


@dataclass(frozen=True, slots=True)
class Counted:
    """Some of the things a check read, by what holds of them ("not checked"):
    its count is said beside the check, and its names when the check opens,
    each a link to its page as ``of`` (``entity_of``) names it."""

    said: str
    names: tuple[str, ...]
    of: str


def tallied(counts: Iterable[Counted]) -> str:
    """Each of ``counts`` as its count, the ones that name nothing left out."""

    return str(dotted(*(f"{len(each.names)} {each.said}" for each in counts if each.names)))


def _read(evidence: str | Listed[str]) -> str:
    """Evidence as the text a check keeps, a run's parts joined, a toned
    value keeping its tone."""

    return evidence if isinstance(evidence, str) else str(evidence)


@dataclass(frozen=True, slots=True, kw_only=True)
class Reading:
    """What one check found. Built only by ``met``, ``unmet`` and
    ``unavailable``, so each carries only what its standing can mean."""

    standing: Standing
    # What it read, as values a reader can check (a host, a key, a count).
    evidence: str = ""
    # Why an unavailable check could not be read, in words.
    unread: str = ""
    # Met, with a limit the reader should see: a login whose service offers
    # nothing narrower is the best it can be, not a clean pass.
    limited: bool = False
    # What would let HQ read an unavailable check, and where that is done.
    fix: str = ""
    fix_url: str = ""
    # What a reader must hold to be told the evidence: the read gates of the
    # connection families whose instances it names.
    read_capabilities: tuple[str, ...] = ()
    # Why it stands so, in a sentence, kept apart from the evidence so the
    # reasoning and the reading are never confused for each other.
    detail: str = ""
    # The rules behind it, where what decided it had rules.
    rules: tuple[str, ...] = ()
    # What it read, by what holds of each, where its evidence counts them.
    counts: tuple[Counted, ...] = ()
    # The rule of the finding that already states what leaves it unmet, so its
    # standard raises no second item for one fact.
    stated_by: str = ""

    @classmethod
    def met(
        cls,
        evidence: str | Listed[str] = "",
        *,
        limited: bool = False,
        detail: str = "",
        rules: tuple[str, ...] = (),
        counts: tuple[Counted, ...] = (),
    ) -> Self:
        return cls(
            standing=Standing.MET, evidence=_read(evidence), limited=limited, detail=detail, rules=rules, counts=counts
        )

    @classmethod
    def unmet(
        cls,
        evidence: str | Listed[str] = "",
        *,
        read_capabilities: tuple[str, ...] = (),
        detail: str = "",
        rules: tuple[str, ...] = (),
        counts: tuple[Counted, ...] = (),
        stated_by: str = "",
        fix: str = "",
        fix_url: str = "",
    ) -> Self:
        return cls(
            standing=Standing.UNMET,
            evidence=_read(evidence),
            read_capabilities=read_capabilities,
            detail=detail,
            rules=rules,
            counts=counts,
            stated_by=stated_by,
            fix=fix,
            fix_url=fix_url,
        )

    @classmethod
    def unavailable(
        cls,
        unread: str = "",
        *,
        evidence: str | Listed[str] = "",
        fix: str = "",
        fix_url: str = "",
        detail: str = "",
        counts: tuple[Counted, ...] = (),
    ) -> Self:
        return cls(
            standing=Standing.UNAVAILABLE,
            evidence=_read(evidence),
            unread=unread,
            fix=fix,
            fix_url=fix_url,
            detail=detail,
            counts=counts,
        )

    @classmethod
    def judged(
        cls, holds: bool, evidence: str | Listed[str] = "", *, detail: str = "", rules: tuple[str, ...] = ()
    ) -> Self:
        """Met or not, from the one judgment that decides it."""

        return (cls.met if holds else cls.unmet)(evidence, detail=detail, rules=rules)


@dataclass(frozen=True, slots=True)
class Break:
    """A change to a standard's kept record that fails its check together with
    the checks named in ``also``, whose judgment rests on the same fact."""

    change: Mapping[str, Any]
    also: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    label: str
    test: Callable[[Any], Reading]
    why: str
    # What a person does to meet it; None where nothing they do settles it.
    fix: Do | None
    # Someone or something gaining reach, rather than a setting drifting.
    serious: bool = False
    # The rule that raises it on the queue, where one does: its subject's
    # page draws that rule's row in its place (``Measurement.notes``).
    raised_by: str = field(default="", kw_only=True)
    # Which group of a standard it belongs to, for a page that groups them.
    scope: str = ""
    # Whether it applies to a given subject; every subject when None.
    applies: Callable[[Any], bool] | None = None
    # What is wrong when it fails, in a clause a list of failures reads as
    # ("vulnerability alerts are off"); the label says what passing is.
    unmet: str = field(kw_only=True)
    # The step of a request's path it is decided at (``path_model.Hop.step``),
    # for a check a request is measured against; HQ's own hop when the path
    # has no such step.
    hop: str = field(default="hq", kw_only=True)
    # The security boundary it belongs to, and what enforces it.
    boundary: str = field(default="", kw_only=True)
    mechanism: str = field(default="", kw_only=True)
    # Its examples, for a check of a standard that has them (``Examples``):
    # changes to the kept record it alone fails, or fails with the checks a
    # ``Break`` names (none for a check that is only ever met or not read), and
    # changes it still meets.
    breaks: tuple[Mapping[str, Any] | Break, ...] | None = field(default=None, kw_only=True)
    keeps: tuple[Mapping[str, Any], ...] = field(default=(), kw_only=True)

    @property
    def why_said(self) -> str:
        """Why it matters as a sentence, where ``why`` may be a clause of what it stops."""

        if not self.why or self.why.endswith("."):
            return self.why
        return ended(f"Stops {self.why}")


@dataclass(frozen=True, slots=True, kw_only=True)
class Examples:
    """A standard decided from its subject alone, shown at work as every Part
    shows itself in its example: the record of a subject that meets every
    check, those of one nothing was read for, and how a subject is built from
    a record. Each check's ``breaks`` and ``keeps`` change the kept record,
    and one test walks them all. A record's ``settings`` are the Django
    settings it is measured under, for a check that reads them."""

    checks: tuple[Check, ...]
    subject: Callable[[Mapping[str, Any]], Any]
    kept: Mapping[str, Any]
    unread: tuple[Mapping[str, Any], ...] = ({},)
    # Whether a subject is offered the fix of a check it fails as it is done
    # (commands, a change to paste) or told why not.
    fixed: Callable[[Any, Check], bool] | None = None

    def __post_init__(self) -> None:
        if undeclared := [check.id for check in self.checks if check.breaks is None]:
            raise ValueError(f"declare what breaks each check, or () where nothing can: {', '.join(undeclared)}")

    def record(self, change: Mapping[str, Any]) -> dict[str, Any]:
        """The kept record with ``change`` laid over it."""

        return _laid(self.kept, change)


def _laid(record: Mapping[str, Any], change: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **record,
        **{
            key: _laid(record[key], value)
            if isinstance(value, Mapping) and isinstance(record.get(key), Mapping)
            else value
            for key, value in change.items()
        },
    }


@dataclass(frozen=True, slots=True)
class CheckResult:
    check: Check
    reading: Reading
    # Why it is failed on purpose, for an ``intended`` result.
    reason: str = ""
    # An unmet check is a fault; otherwise an open item, shown quietly.
    enforced: bool = True

    @property
    def state(self) -> str:
        """Its standing, or ``intended`` for a check failed on purpose."""

        return INTENDED if self.reason else self.reading.standing

    @property
    def met(self) -> bool:
        return self.reading.standing is Standing.MET

    @property
    def group(self) -> str:
        """The checks it is drawn among in a meter: those of its scope."""

        return self.check.scope

    @property
    def tone(self) -> str:
        if self.met:
            return Tone.NEUTRAL if self.reading.limited else Tone.GOOD
        if self.state == Standing.UNMET and self.enforced:
            return Tone.SERIOUS if self.check.serious else Tone.ATTENTION
        return Tone.NEUTRAL


@dataclass(frozen=True, slots=True)
class Measurement:
    subject: Any
    results: tuple[CheckResult, ...]
    # Whether an unmet check is a fault (Advanced HQ posture, for HQ's own).
    enforced: bool = True
    # What a finding about one check offers (``findings.standard.Help``), for
    # a standard whose subject has its fix written for it.
    helps: Callable[[Check], Any] | None = None
    # The kind of reading its checks are measured on, which its findings ask
    # again to be checked on fresh data; "" where none is.
    reads: str = ""

    @property
    def met(self) -> int:
        return sum(1 for result in self.results if result.state == Standing.MET)

    @property
    def measured(self) -> int:
        return sum(1 for result in self.results if result.state != Standing.UNAVAILABLE)

    @property
    def unread(self) -> int:
        return len(self.results) - self.measured

    @property
    def unmet(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if result.state == Standing.UNMET)

    @property
    def short(self) -> tuple[CheckResult, ...]:
        """The checks read and not met, on purpose or not: what ``met`` of
        ``measured`` falls short by."""

        return tuple(result for result in self.results if result.state not in (Standing.MET, Standing.UNAVAILABLE))

    @property
    def tone(self) -> Tone:
        """The tone of ``met`` of ``measured``: good only when nothing falls
        short, else the tone of its worst shortfall, so a count under its total
        never reads as one at it."""

        return Tone.worst(result.tone for result in self.short)

    @property
    def count_line(self) -> str:
        """ "5 of 7 met · not met: Tailnet lock is on · 1 not read yet": a count
        names what it is short of, and an unread check is not counted as unmet."""

        parts = [f"{self.met} of {len(self.results)} met"]
        if self.unmet:
            parts.append(f"not met: {', '.join(result.check.label for result in self.unmet)}")
        if self.unread:
            parts.append(f"{self.unread} not read yet")
        return str(dotted(*parts))

    @property
    def shortfalls(self) -> tuple[Phrase, ...]:
        """What each unmet check lacks, in attention."""

        return tuple(Phrase(result.check.unmet, Tone.ATTENTION) for result in self.unmet)

    @property
    def passing(self) -> Phrase:
        """How many checks pass, those failed by design among them and named, in ``tone``."""

        said = f"{self.met + len(self.intended)} of {counted(self.measured, 'check passes', 'checks pass')}"
        return Phrase(f"{said}, {len(self.intended)} by design" if self.intended else said, self.tone)

    @property
    def summary(self) -> str:
        """How many checks pass, then what is wrong in each that fails: what a
        meter of the results says as one control."""

        if not self.unmet:
            return str(self.passing)
        return f"{self.passing}; {', '.join(result.check.unmet for result in self.unmet)}"

    @property
    def intended(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if result.state == INTENDED)

    @property
    def serious(self) -> bool:
        return any(result.check.serious for result in self.unmet)

    @property
    def serious_unmet(self) -> str:
        """What is wrong in each serious check it fails, a line each: what a
        mark that it is serious says on hover."""

        return "\n".join(result.check.unmet for result in self.unmet if result.check.serious)

    def notes(self, drawn: Iterable[str] = ()) -> tuple[dict[str, Any], ...]:
        """The rows its subject's page draws beside the queue's own, whose
        rules are ``drawn``: each check it does not meet that none of them
        raises (``Check.raised_by``), serious first, as a note, since only the
        queue's row asks someone to act; then each it fails by design, with why."""

        unmet = sorted(
            (result for result in self.unmet if not result.check.raised_by or result.check.raised_by not in drawn),
            key=lambda result: not result.check.serious,
        )
        read = ControllerSweepCommand(kinds=(self.reads,)) if self.reads else None
        noted = tuple(
            replace(
                worded(
                    _rule(result.check),
                    (result.check,),
                    [(None, result)],
                    said=[self.helps(result.check)] if self.helps else None,
                ),
                severity=Tone.NEUTRAL,
                read_now=read,
            )
            for result in unmet
        ) + tuple(
            Finding(
                rule=_rule(result.check),
                subject="",
                claim=f"{result.check.unmet} by design",
                severity=Tone.GOOD,
                gist=result.reason,
            )
            for result in self.intended
        )
        return dashboard.finding_rows("standards", "Standards", noted)

    def state_of(self, check_id: str) -> str:
        """``met``, ``unmet``, ``intended``, ``unavailable``, or blank for a check that does not apply."""

        return next((result.state for result in self.results if result.check.id == check_id), "")


def measure(
    subject: Any,
    standard: tuple[Check, ...],
    intended: Mapping[str, str] | None = None,
    *,
    enforced: bool = True,
    quiet: tuple[Check, ...] = (),
    helps: Callable[[Check], Any] | None = None,
    reads: str = "",
) -> Measurement:
    """``subject`` against every check in ``standard`` that applies to it.
    ``intended`` maps a check it fails on purpose to why; with ``enforced``
    false an unmet check is an open item rather than a fault, as it is for
    each check in ``quiet``; ``helps`` words each finding's fix; ``reads``
    is the kind of reading the checks are measured on."""

    results = []
    for check in standard:
        if check.applies is not None and not check.applies(subject):
            continue
        reading = check.test(subject)
        reason = (intended or {}).get(check.id, "") if reading.standing is Standing.UNMET else ""
        results.append(CheckResult(check, reading, reason, enforced and not any(check is held for held in quiet)))
    return Measurement(subject, tuple(results), enforced, helps, reads)


def _rule(check: Check) -> str:
    # Its own name, apart from every estate rule's: a check's finding is drawn on its subject's page alone.
    return f"standard.{check.id}"
