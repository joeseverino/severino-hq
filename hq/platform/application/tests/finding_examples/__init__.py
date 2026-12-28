"""Each finding rule shown at work, as every Part shows itself in its example.

A rule module's examples live here at the path it has under the application,
as ``EXAMPLES``: for each of its rules, the estates it raises something in and
what it raises there, and those it stays quiet in. One test walks them all
(``test_finding_examples``) and holds every raised finding to the
promises every finding keeps, so a new rule needs its examples and no test.
Kept with the tests, so no image ships them and loading HQ never loads them.
"""

from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from hq.domains.analytics.models import AnalyticsSite, RumDaily
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.testing import connection

from ...decisions import Doing
from ...findings.model import LookInto
from ...findings.steps import ByHand, Do
from ...tone import Tone

# The instant every example is walked at, the clock held there, so what a
# finding says of a moment is the same on every run.
AT = datetime(2026, 1, 15, 12, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Ago:
    """An instant ``age`` before ``AT``, written as the controller writes one."""

    age: timedelta

    def written(self) -> str:
        return (AT - self.age).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**age: float) -> Ago:
    return Ago(timedelta(**age))


NOW = ago()


@dataclass(frozen=True, slots=True)
class Stored:
    """One kind's reading as a sweep stored it: its records, and the
    snapshot's own fields where they differ from a connected, reachable
    sweep's (``reachable``, ``error``, ``age``), as ``inventory_testing.store``
    takes them."""

    records: Sequence[Mapping[str, Any]] = ()
    fields: Mapping[str, Any] = field(default_factory=dict)


def stored(*records: Mapping[str, Any], **fields: Any) -> Stored:
    return Stored(records, fields)


def answering(answers: Mapping[str, Any]) -> ExitStack:
    """Each function of the application ``answers`` names (``module.function``)
    answering its value until the stack is left: none of them where one is
    refused, so an example that cannot be built leaves nothing to the next test."""

    with ExitStack() as stack:
        for name, value in answers.items():
            stack.enter_context(mock.patch(f"hq.platform.application.{name}", return_value=value))
        return stack.pop_all()


def visited(*hosts: str) -> None:
    """Analytics counting visitors to each of ``hosts`` the day before ``AT``,
    so each serves a site HQ knows of."""

    for host in hosts:
        site = AnalyticsSite.objects.create(site_tag=f"tag-{host}", host=host)
        RumDaily.objects.create(
            site=site,
            date=AT.date() - timedelta(days=1),
            dimension=RumDaily.Dimension.PATH,
            value="/",
            pageviews=250,
            visits=200,
            sample_interval=1,
        )


def managed(kind: str) -> None:
    """A managing connection of each provider ``kind`` acts through, so a
    record of it can be asked to change, as its own page would offer."""

    for provider in PROVIDERS[kind].connection_providers:
        connection(provider, manages=True)


# A finding's line: the same on every page, or away from its subject's
# page and on it, which names the subject already.
type Line = str | tuple[str, str]


@dataclass(frozen=True, slots=True)
class Raised:
    """What one finding says that tells it apart: its line, its severity
    (its rule's, unless given) and the commands HQ offers to run, and, where
    an example is about them, its gist, its reason, its evidence, what a person does about it and
    the label and address of what its card leads with, and what follows from it."""

    line: Line
    _: KW_ONLY
    severity: Tone | None = None
    # What HQ read of this one, as its row says it under the title.
    gist: str | None = None
    presses: tuple[str, ...] = ()
    evidence: tuple[tuple[str, str], ...] | None = None
    steps: tuple[ByHand | Do, ...] | None = None
    # Why HQ would refuse every press it offers for it now.
    reason: str | None = None
    primary: tuple[str, str] | None = None
    # The page its title opens, where an example is about what it links.
    opens: str | None = None
    # What a playbook that investigates it is run on, where an example is about that.
    look_into: LookInto | None = None
    # What it offers beside its steps, by its words, where an example is about that.
    beside: tuple[str, ...] = ()
    # The titles of what follows from it, said beneath it once every rule is derived.
    beneath: tuple[str, ...] = ()
    # The occurrence a notice tells of, as it is written; none for a problem.
    notice: str | None = None
    # What its notification row asks of its reader (``decisions.doing``), where an example is about that.
    asks: Doing | None = None

    @property
    def said(self) -> str:
        return self.line if isinstance(self.line, str) else self.line[0]

    @property
    def here(self) -> str:
        return self.line if isinstance(self.line, str) else self.line[1]


# What an example raises: a finding, or its line alone.
type Says = Raised | Line


@dataclass(frozen=True, slots=True, kw_only=True)
class Example:
    """An estate a rule reads: the readings stored for it, by kind;
    ``given``, which writes the rows it holds beyond them (a declared
    resource, a record of HQ's own) and may return what the estate is read
    inside (a connection family offered); the settings HQ runs under and the
    addresses its own machine answers on beside loopback; and what the rule
    raises there, in the order of its lines, a line alone where that tells
    it apart."""

    readings: Mapping[str, Sequence[Mapping[str, Any]] | Stored] = field(default_factory=dict)
    given: Callable[[], object] | None = None
    settings: Mapping[str, Any] = field(default_factory=dict)
    hq_at: tuple[str, ...] = ()
    raises: tuple[Says, ...] = ()

    def __post_init__(self) -> None:
        said = tuple(_raised(item) for item in self.raises)
        object.__setattr__(self, "raises", said)


def played(rule: str) -> tuple[str, ...]:
    """The press a rule its playbook settles offers, in its rule's words."""

    from ...findings.rules import rule_for

    return (rule_for(rule).remedy.step.label,)


def otherwise(rule: str) -> tuple[Do]:
    """What a rule HQ settles with a press says to do where no press would run now."""

    from ...findings.rules import rule_for

    return (rule_for(rule).remedy.otherwise.step,)


def on(subject: str, claim: str = "") -> tuple[str, str]:
    """``claim`` as said away from its subject's page, led by its name, and on
    it; with none, its rule's own (``Examples``)."""

    return (f"{subject}: {claim}" if claim else subject), claim


def _raised(item: Says) -> Raised:
    return item if isinstance(item, Raised) else Raised(item)


@dataclass(frozen=True, slots=True)
class Examples:
    """A rule's examples: at least one estate it raises something in, and one it is quiet in."""

    rule: str
    fires: tuple[Example, ...]
    quiet: tuple[Example, ...]
    # The kinds it raises something without that it would not raise with them
    # read, and that is true: each says why where it is named.
    unread: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.fires or not all(example.raises for example in self.fires):
            raise ValueError(f"Rule {self.rule!r} needs an example it raises something in, saying what.")
        if not self.quiet or any(example.raises for example in self.quiet):
            raise ValueError(f"Rule {self.rule!r} needs an example it is quiet in.")
        object.__setattr__(self, "fires", tuple(self._told(example) for example in self.fires))

    def _told(self, example: Example) -> Example:
        from ...findings.rules import rule_for

        rule = rule_for(self.rule)
        raises = tuple(
            replace(raised, line=on(raised.said, rule.claim or rule.title)) if not raised.here else raised
            for raised in example.raises
        )
        return replace(example, raises=raises)


def holding(*rows: Callable[[], object], raises: tuple[Says, ...] = ()) -> Example:
    """HQ holding the records each of ``rows`` writes, read inside what the last returns."""

    def given() -> object:
        return [row() for row in rows][-1] if rows else None

    return Example(given=given, raises=raises)
