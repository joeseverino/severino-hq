"""How a standard's unmet checks become findings: ``Standard`` raises them on
Needs you and ``worded`` words each, on the queue and its subject's page alike.
Apart from ``standards`` so the checks, which much of HQ imports, load no
finding vocabulary."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from functools import partial
from typing import Any

from ..checks import Check
from ..labels import lower_first
from ..standards import CheckResult, Measurement
from ..tone import Tone
from ..workflow_contracts import ActionLink
from .model import Finding, FindingEstate, FindingRule, Level, level_at
from .steps import Advice, Press, Yours


class Per(StrEnum):
    """One finding per check, naming each subject that fails it, or one per
    subject, folding each check it fails."""

    CHECK = "check"
    SUBJECT = "subject"


@dataclass(frozen=True, slots=True, kw_only=True)
class Measured:
    """One subject of a standard, measured, and how a finding about it names it."""

    measurement: Measurement
    name: str = ""
    node: str = ""
    part: str = ""
    observed_at: datetime | None = None
    reads: str = ""
    # Asked only of a subject a finding is raised about, since what reaches it is costly to derive.
    reach: Callable[[Tone], tuple[Tone, str]] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Help:
    """What a standard's finding offers for one check beyond its fix in words:
    the commands HQ runs, the steps that stand in for its fix, and why HQ
    cannot settle it where that is the check's own rather than its standard's."""

    fixes: tuple[Advice, ...] = ()
    offers: tuple[ActionLink, ...] = ()
    why: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class Standard:
    """A standard whose unmet checks are raised on Needs you, by its own rule."""

    name: str
    title: str
    levels: tuple[Level, ...]
    checks: tuple[Check, ...]
    subjects: Callable[[FindingEstate], Iterable[Measured]]
    raises: Per
    remedy: Yours
    primary: Callable[[], ActionLink] | None = None
    helps: Callable[[Check, tuple[Measured, ...]], Help] | None = None

    def __post_init__(self) -> None:
        stands = {level.severity for level in self.levels}
        if unsaid := [check.id for check in self.checks if _severity((check,)) not in stands]:
            raise ValueError(f"{self.name}: no level says the bar these checks stand at: {', '.join(unsaid)}")

    def rule(self, **declared: Any) -> FindingRule:
        """Its rule, gathered since it reads HQ's records rather than the projection."""

        return FindingRule(
            self.name,
            self.title,
            self.levels,
            self,
            remedy=self.remedy,
            gathered=True,
            **declared,
        )

    def __call__(self, estate: FindingEstate) -> tuple[Finding, ...]:
        measured = tuple(self.subjects(estate))
        unmet = [
            (item, result)
            for item in measured
            for result in item.measurement.unmet
            if result.check in self.checks and not result.reading.stated_by
        ]
        groups: list[tuple[list[tuple[Measured, CheckResult]], Measured | None]] = (
            [([pair for pair in unmet if pair[1].check is check], None) for check in self.checks]
            if self.raises is Per.CHECK
            else [([pair for pair in unmet if pair[0] is about], about) for about in measured]
        )
        found = []
        for failing, about in groups:
            if failing:
                checks = tuple(result.check for _item, result in failing) if about else (failing[0][1].check,)
                said = [self.helps(check, _subjects(failing)) for check in checks] if self.helps else None
                primary = self.primary() if self.primary else None
                found.append(
                    worded(
                        checks,
                        failing,
                        partial(level_at, self.levels),
                        about=about,
                        said=said,
                        primary=primary,
                        remedy=self.remedy,
                    )
                )
        return tuple(found)


def _severity(checks: Iterable[Check]) -> Tone:
    return Tone.SERIOUS if any(check.serious for check in checks) else Tone.ATTENTION


def _subjects(failing: Sequence[tuple[Measured | None, CheckResult]]) -> tuple[Measured, ...]:
    return tuple({id(item): item for item, _result in failing if item is not None}.values())


def worded(
    checks: tuple[Check, ...],
    failing: Sequence[tuple[Measured | None, CheckResult]],
    level: Callable[[Tone], Level],
    *,
    about: Measured | None = None,
    said: list[Help] | None = None,
    primary: ActionLink | None = None,
    remedy: Yours | None = None,
) -> Finding:
    """What is wrong as the claim, led by the subject's name for a finding
    about one; what reaches it as its gist; where it fails and what was read
    as the evidence; and each fix as a step, with why it matters, unless its
    help names its own."""

    helped = said or [Help()] * len(checks)
    clauses = [check.unmet for check in checks]
    subjects = _subjects(failing)
    named = [item.name for item in subjects if item.name]
    severity, reached = _severity(checks), ""
    if about and about.reach:
        severity, reached = about.reach(severity)
    return Finding(
        subject=about.node if about else "",
        part=about.part if about else checks[0].id,
        part_label=about.name if about else "",
        claim=", ".join((clauses[0], *map(lower_first, clauses[1:]))),
        crossed=level(severity),
        gist=reached,
        evidence=(
            *((("Not met in", ", ".join(named)),) if named and not about else ()),
            *dict.fromkeys(
                (result.check.label, result.reading.evidence) for _item, result in failing if result.reading.evidence
            ),
        ),
        primary=primary,
        steps=(
            *dict.fromkeys(fix for help in helped for fix in help.fixes if isinstance(fix, Press)),
            *(
                step
                for check, help in zip(checks, helped, strict=True)
                for step in (
                    tuple(fix for fix in help.fixes if not isinstance(fix, Press))
                    or ((replace(check.fix, notes=why(check, reached)),) if check.fix else ())
                )
            ),
        ),
        offers=tuple(dict.fromkeys(offer for help in helped for offer in help.offers)),
        remedy=replace(remedy, why=own)
        if remedy and (own := next((help.why for help in helped if help.why), ""))
        else None,
        read_capabilities=tuple(
            dict.fromkeys(name for _item, result in failing for name in result.reading.read_capabilities)
        ),
        count=0 if about else len(named),
        observed_at=min((item.observed_at for item in subjects if item.observed_at), default=None),
        reads=next((item.reads for item in subjects if item.reads), ""),
    )


def why(check: Check, said: str = "") -> tuple[str, ...]:
    """Why a check matters, as the note under its fix, unless the finding
    already ``said`` it."""

    return (check.why_said,) if check.why_said and check.why_said not in said else ()
