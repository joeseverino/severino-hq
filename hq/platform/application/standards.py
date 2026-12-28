"""A standard something is held to, and how one thing measures against it.

One primitive for every standard HQ keeps (HQ's own, a repository's access and
settings, how a container is run), so each check says why it matters and how
to fix it. "Cannot read" is never "not met", and a check a subject's job
requires it to fail, declared or derived with the reason, is "by design" and never a gap.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .checks import Check, Reading, Standing
from .labels import dotted
from .tone import Phrase, Tone
from .ui import counted
lazy from . import dashboard
lazy from .cadence import ControllerSweepCommand
lazy from .findings.derived import resolved
lazy from .findings.model import Finding, Level
lazy from .findings.standard import worded
lazy from .findings.told import Told
lazy from .security_checks import asked, faulted

if TYPE_CHECKING:
    from .security import Principal


# A result, not a standing: a check failed on purpose, for a declared reason.
INTENDED = "intended"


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
    def passes(self) -> bool:
        """Met, or failed by design: what every count, mark and list of the
        checks that pass reads."""

        return self.met or self.state == INTENDED

    @property
    def group(self) -> str:
        """The checks it is drawn among in a meter: those of its scope."""

        return self.check.scope

    @property
    def tone(self) -> Tone:
        if self.passes:
            return Tone.GOOD
        if self.state == Standing.UNMET and self.enforced:
            return Tone.SERIOUS if self.check.serious else Tone.ATTENTION
        return Tone.NEUTRAL


@dataclass(frozen=True, slots=True)
class Measurement:
    subject: Any
    results: tuple[CheckResult, ...]
    # Whether an unmet check is a fault (with advanced security checks, for HQ's own).
    enforced: bool = True
    # What a finding about one check offers (``findings.standard.Help``), for
    # a standard whose subject has its fix written for it.
    helps: Callable[[Check], Any] | None = None
    # The kind of reading its checks are measured on, which its findings ask
    # again to be checked on fresh data; "" where none is.
    reads: str = ""

    @property
    def met(self) -> int:
        """How many of its checks pass, those failed by design among them."""

        return sum(1 for result in self.results if result.passes)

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
    def tone(self) -> Tone:
        """Good when every check passes, a check failed by design among them,
        neutral while one is not read, else the tone of its worst unmet check."""

        return Tone.NEUTRAL if self.unread and not self.unmet else Tone.worst(result.tone for result in self.unmet)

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
        """How many checks pass, those failed by design among them and named,
        and how many were not read, in ``tone``."""

        said = f"{self.met} of {counted(self.measured, 'check passes', 'checks pass')}"
        designed = f"{len(self.intended)} by design" if self.intended else ""
        unread = f"{self.unread} not read" if self.unread else ""
        return Phrase(", ".join(filter(None, (said, designed, unread))), self.tone)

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

    def notes(self, principal: Principal, drawn: Iterable[str] = ()) -> list[Told]:
        """The rows its subject's page draws beside Notifications' own, whose
        rules are ``drawn``: each check it does not meet that none of them
        raises (``Check.raised_by``), serious first, as a note, since only a
        notification row asks someone to act, its steps what ``principal`` is shown
        as on any finding (``resolved``); then each it fails by design, with why."""

        unmet = sorted(
            (result for result in self.unmet if not result.check.raised_by or result.check.raised_by not in drawn),
            key=lambda result: not result.check.serious,
        )
        read = ControllerSweepCommand(kinds=(self.reads,)) if self.reads else None
        noted = tuple(
            replace(
                resolved(
                    replace(
                        worded(
                            (result.check,),
                            [(None, result)],
                            lambda _severity: Level(Tone.NEUTRAL),
                            said=[self.helps(result.check)] if self.helps else None,
                        ),
                        rule=_rule(result.check),
                    ),
                    principal,
                ),
                read_now=read,
            )
            for result in unmet
        ) + tuple(
            Finding(
                rule=_rule(result.check),
                claim=f"{result.check.unmet} by design",
                crossed=Level(Tone.GOOD),
                gist=result.reason,
            )
            for result in self.intended
        )
        return dashboard.offered_rows(dashboard.finding_rows("standards", "Standards", noted, {}), principal)

    def state_of(self, check_id: str) -> str:
        """``met``, ``unmet``, ``intended``, ``unavailable``, or blank for a check that does not apply."""

        return next((result.state for result in self.results if result.check.id == check_id), "")


def measure(
    subject: Any,
    standard: tuple[Check, ...],
    intended: Mapping[str, str] | None = None,
    *,
    enforced: bool = True,
    helps: Callable[[Check], Any] | None = None,
    reads: str = "",
) -> Measurement:
    """``subject`` against every check in ``standard`` that applies to it,
    but one about a tool the install does not have (``asked``).
    ``intended`` maps a check it fails on purpose to why; with ``enforced``
    false an unmet check is an open item rather than a fault, as it is for
    each check ``faulted`` says is one; ``helps`` words each finding's fix; ``reads``
    is the kind of reading the checks are measured on."""

    results = []
    for check in standard:
        if not asked(check.tools) or (check.applies is not None and not check.applies(subject)):
            continue
        reading = check.test(subject)
        reason = (intended or {}).get(check.id, "") if reading.standing is Standing.UNMET else ""
        results.append(CheckResult(check, reading, reason, enforced and faulted(check)))
    return Measurement(subject, tuple(results), enforced, helps, reads)


def _rule(check: Check) -> str:
    # Its own name, apart from every estate rule's: a check's finding is drawn on its subject's page alone.
    return f"standard.{check.id}"
