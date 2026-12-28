"""One thing HQ asks of a record: whether it holds, with what was read, or why it could not be read.

A standard measures its subject by ``Check`` (``standards.measure``), and a
command names what its record must meet by ``Need`` (``CapabilitySpec.needs``),
so a press drawn unusable and a call refused read one declaration.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import KW_ONLY, dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, Self

from .labels import Listed, dotted, say
from .record_errors import HostRefusal, PolicyError, Sentence, worded
from .tone import Tone, Toned
from .ui import ended

if TYPE_CHECKING:
    from .findings.steps import Do
    from .refusal_status import RefusalDetails


class Standing(Toned):
    """Where one check stands: every word a page says of it is a view of this.
    Its tone is a rung of a check ladder's: a check that cannot be read is one
    to look at, never a fault."""

    MET = "met", Tone.GOOD
    UNMET = "unmet", Tone.SERIOUS
    UNAVAILABLE = "unavailable", Tone.ATTENTION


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
    # What would let HQ read an unavailable check, and where that is done.
    fix: str = ""
    fix_url: str = ""
    # What a reader must hold to be told the evidence: the read gates of the
    # connection families whose instances it names.
    read_capabilities: tuple[str, ...] = ()
    # Why it stands so, in a sentence, kept apart from the evidence so the
    # reasoning and the reading are never confused for each other. It may name
    # what it read, which ``refusal`` never does.
    detail: str = ""
    # The words a command is refused with over it, all of them HQ's own.
    refusal: Sentence = worded("")
    # The rules behind it, where what decided it had rules.
    rules: tuple[str, ...] = ()
    # What it read, by what holds of each, where its evidence counts them.
    counts: tuple[Counted, ...] = ()
    # The rule of the finding that already states what leaves it unmet, so its
    # standard raises no second item for one fact.
    stated_by: str = ""
    # Whether what leaves it unmet ends by itself while HQ watches (a removal
    # in progress), so nothing about it is the reader's to do.
    settles: bool = False
    # What a command's refusal over it carries beside its sentence.
    details: RefusalDetails | None = None

    @classmethod
    def met(
        cls,
        evidence: str | Listed[str] = "",
        *,
        detail: str = "",
        rules: tuple[str, ...] = (),
        counts: tuple[Counted, ...] = (),
    ) -> Self:
        return cls(standing=Standing.MET, evidence=_read(evidence), detail=detail, rules=rules, counts=counts)

    @classmethod
    def unmet(
        cls,
        evidence: str | Listed[str] = "",
        *,
        read_capabilities: tuple[str, ...] = (),
        detail: Sentence = worded(""),
        note: str = "",
        rules: tuple[str, ...] = (),
        counts: tuple[Counted, ...] = (),
        stated_by: str = "",
        fix: str = "",
        fix_url: str = "",
        settles: bool = False,
        details: RefusalDetails | None = None,
    ) -> Self:
        """``detail`` is said by a command's refusal too; a ``note``, which
        names what was read, only where the check is."""

        return cls(
            standing=Standing.UNMET,
            evidence=_read(evidence),
            read_capabilities=read_capabilities,
            detail=detail or note,
            refusal=detail,
            rules=rules,
            counts=counts,
            stated_by=stated_by,
            fix=fix,
            fix_url=fix_url,
            settles=settles,
            details=details,
        )

    @classmethod
    def unavailable(
        cls,
        unread: Sentence = worded(""),
        *,
        note: str = "",
        evidence: str | Listed[str] = "",
        fix: str = "",
        fix_url: str = "",
        detail: str = "",
        counts: tuple[Counted, ...] = (),
    ) -> Self:
        """``unread`` is said by a command's refusal too; a ``note``, which
        names what could not be read, only where the check is."""

        return cls(
            standing=Standing.UNAVAILABLE,
            evidence=_read(evidence),
            unread=unread or note,
            refusal=unread,
            fix=fix,
            fix_url=fix_url,
            detail=detail,
            counts=counts,
        )

    @classmethod
    def judged(
        cls,
        holds: bool,
        evidence: str | Listed[str] = "",
        *,
        detail: Sentence = worded(""),
        note: str = "",
        rules: tuple[str, ...] = (),
    ) -> Self:
        """Met or not, from the one judgment that decides it."""

        if holds:
            return cls.met(evidence, detail=detail or note, rules=rules)
        return cls.unmet(evidence, detail=detail, note=note, rules=rules)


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
    why: str = ""
    # What a person does to meet it; None where nothing they do settles it.
    fix: Do | None = None
    # Someone or something gaining reach, rather than a setting drifting.
    serious: bool = False
    # The rule that raises it in Notifications, where one does: its subject's
    # page draws that rule's row in its place (``Measurement.notes``).
    raised_by: str = field(default="", kw_only=True)
    # Which group of a standard it belongs to, for a page that groups them.
    scope: str = ""
    # Whether it applies to a given subject; every subject when None.
    applies: Callable[[Any], bool] | None = None
    # The tools it is about, each a connection provider's name: where the
    # install has none of them it is no check of that install (``security_checks.asked``).
    tools: tuple[str, ...] = field(default=(), kw_only=True)
    # What is wrong when it fails, in a clause a list of failures reads as
    # ("vulnerability alerts are off"); the label says what passing is.
    unmet: Sentence = field(kw_only=True)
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


def asks(work: Callable[[Any], object]) -> Callable[[Any], Reading]:
    """A need's test that is ``work`` itself, for one a handler works its
    answer out by: met where it answers, and unmet in its own words where it
    refuses, so the refusal is written once however many places ask it."""

    def test(subject: Any) -> Reading:
        try:
            work(subject)
        except HostRefusal as refused:
            why = refused.refused
            return Reading.unmet(detail=refused.reason, details=why.details, settles=why.settles)
        return Reading.met()

    return test


@dataclass(frozen=True, slots=True)
class Need:
    """One thing a command needs of its record, asked before its change is
    drawn, held, approved or run."""

    id: str
    # Whether it holds, or a ``Reading`` where a refusal says what was read.
    test: Callable[[Any], Reading | bool]
    # The sentence a call is refused with, less its period.
    unmet: Sentence
    _: KW_ONLY
    # Whether it applies to a given record; every record when None.
    applies: Callable[[Any], bool] | None = field(default=None, kw_only=True)


class Broken(NamedTuple):
    """The need that keeps a command from its record, and what it read."""

    need: Need
    reading: Reading

    @property
    def said(self) -> Sentence:
        """The one sentence it is refused with wherever it is asked, which
        names nothing it read: its evidence is a reader's of the record."""

        if self.reading.standing is Standing.UNAVAILABLE:
            return worded(say(t"{self.reading.refusal or 'HQ has not read what this rests on'}."))
        return worded(say(t"{self.reading.refusal or self.need.unmet}."))


def broken(needs: Iterable[Need], subject: Any) -> Broken | None:
    """The first of ``needs`` that applies to ``subject`` and that HQ did not
    read holding, or None: one it could not read keeps a change back as one unmet does."""

    for need in needs:
        if need.applies is not None and not need.applies(subject):
            continue
        found = need.test(subject)
        reading = found if isinstance(found, Reading) else Reading.judged(found)
        if reading.standing is not Standing.MET:
            return Broken(need, reading)
    return None


def require(needs: Iterable[Need], subject: Any) -> None:
    """Refuse a write ``subject`` does not meet ``needs`` for, in the sentence every other place says."""

    if (found := broken(needs, subject)) is not None:
        raise PolicyError(found.said, details=found.reading.details, settles=found.reading.settles)
