"""What a card lists, as data: figures, readings, rows and dated events.

Each is the shape one shared part draws (a band of facts,
``_insight_grid.html``, ``_record_list.html``, ``_timeline.html``), which
``hq_sdk.ui`` exports so an extension fills the same part the host does.
"""

import re
from dataclasses import field
from datetime import date
from typing import Literal, Protocol

from .absence import Absent
from .display_words import QUOTED, display, refused
from .drawings import AllocationBar, Dots, Trend
from .labels import Listed, dotted, restates
from .non_empty import RequiredText, holds_something
from .tone import Phrase, Tone, words_and_tone
lazy from .ui import agreed, counted, counted_forms, ended


@display
class Counted:
    """A number of things and their words for one and for many: the label of a
    figure that counts, which agrees with it ("1 Draft", "3 Drafts").

    ``many`` may be left out for a single regular noun, as ``counted`` allows.
    """

    count: int
    one: str
    many: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "many", counted_forms(self.one, self.many or None)[1])

    @property
    def words(self) -> str:
        return agreed(self.count, self.one, self.many)

    @property
    def figure(self) -> str:
        return f"{self.count:,}"


# The one line under a fact's value: words, a run of parts, code or a link.
type Reason = str | Listed[str] | RowLink


@display
class Answer:
    """A fact's value as a domain object hands it to ``{% fact value=... %}``:
    the short answer (a state, a count, a version), said in its own tone, the
    one line that says why, which the fact draws as its value and its detail,
    and each thing the short answer counts, which the fact lists whole in the
    panel its value opens. So a sentence has no place but the detail, a list
    that grows with what it counts no place under the figure, a tone has no
    words but the short's, one that asks something of a reader comes with its
    reason, and a line that opens with the answer's words again is dropped
    here, once, as ``asks.Standing`` drops one."""

    lead: str
    because: tuple[()] | tuple[Reason] = ()
    each: tuple[str | RowLink, ...] = ()

    @classmethod
    def of(cls, *phrases: str | Listed[str]) -> Answer:
        """What a thing's phrases come to: the most severe that asks
        something of a reader leads, else the first, and the rest follow it
        as one run. So a fact's tone is always the tone of the words it leads
        with. A phrase that is a run (``dotted``) leads as its text and
        follows as its parts."""

        said = [phrase for phrase in phrases if _spoken(phrase)[0]]
        tones = [_spoken(phrase)[1] for phrase in said]
        asking = [at for at, tone in enumerate(tones) if tone and Tone(tone).acted_on]
        lead = min(asking, key=lambda at: Tone(tones[at]).rank) if asking else 0
        rest = dotted(*(_spoken(phrase)[0] for at, phrase in enumerate(said) if at != lead))
        first = said[lead]
        return cls(Phrase(str(first), tones[lead]) if isinstance(first, Listed) else first, (rest,))

    @property
    def short(self) -> str:
        return words_and_tone(self.lead)[0]

    @property
    def tone(self) -> Tone | Literal[""]:
        return words_and_tone(self.lead)[1]

    def __post_init__(self) -> None:
        kept = tuple(
            line
            for line in self.because
            if line and not (isinstance(line, str | Listed) and restates(str(line), self.short, opening=True))
        )
        object.__setattr__(self, "because", kept)
        _short(self.short, "Answer")
        # What it counts, listed, is a reason as much as a line is.
        if self.tone in (Tone.ATTENTION, Tone.SERIOUS) and not kept and not self.each:
            refused(
                f"Answer({self.short!r}) has the {self.tone} tone and no reason for it.",
                "An answer has a tone to act on and no reason for it.",
            )

    @property
    def said(self) -> str:
        """The answer and its reasons as one line of prose says them, where
        nothing draws the two apart (a message, a finding's evidence)."""

        reasons = self.worded
        return " ".join(ended(part) for part in (self.short, *reasons)) if reasons else self.short

    @property
    def worded(self) -> tuple[str | Listed[str], ...]:
        """Its line where it is words, none where it is a link."""

        return tuple(line for line in self.because if isinstance(line, str | Listed))


def _short(said: str, held_by: str) -> None:
    """Refuse a figure's value that is a sentence, whose place is the line under it."""

    if re.search(r"[.:;!?](?:\s|\Z)", said):
        refused(
            f"{held_by}({said!r}) is a sentence: its reason belongs in the line under it.",
            f"A {held_by}'s value is a sentence: its reason belongs in the line under it.",
        )


def _spoken(phrase: str | Listed[str]) -> tuple[str | Listed[str], Tone | Literal[""]]:
    """What a phrase says and its tone: a run's the first of its parts that has one."""

    if isinstance(phrase, Listed):
        spoken = [words_and_tone(part) for part in phrase]
        return Listed(*(words for words, _ in spoken)), next((tone for _, tone in spoken if tone), "")
    return words_and_tone(phrase)


@display
class Kpi:
    """One figure: what it counts, its value, and a line saying more.

    The shape a band of facts draws as one of its facts (``{% facts
    items=... %}``). A figure that counts things takes a ``Counted`` as its
    label and no value: its label, value and ``is_zero`` are drawn from it.
    """

    label: str | Counted
    # What it holds, or why it holds nothing (``absence.Absent``). A figure
    # that is itself a change is a ``Phrase`` in the tone of the way it went,
    # so a rise and a fall never read alike; one a domain object words is its
    # ``Answer``, whose reasons are its line.
    value: str | Answer | Absent = ""
    # The line under it; a ``Phrase`` where the value is a level and the line
    # says how it moved ("+$120 in 30 days").
    detail: str | Listed[str] = ""
    url: str = ""
    is_zero: bool = False
    # A mark before the label, by its symbol in ``static/img/icons.svg``: what
    # kind of thing the figure counts, for an eye scanning a card of several.
    # A name the set does not draw shows nothing.
    icon: str = ""
    # What the figure looks like beside its value: ``Dots`` for a part of a
    # whole, ``Trend`` for a direction, or under it an ``AllocationBar`` with
    # its legend for the parts the whole is made of. One or none. It repeats
    # what the value and the note already say, so the words stay.
    drawing: Dots | Trend | AllocationBar | None = None
    # Where the line under the value leads, when it counts things with a page
    # of their own ("12 expenses").
    detail_url: str = ""
    # What pointing at the figure says, its whole sentence, where the cell
    # holds only a word or two of it (an hour's forecast).
    tip: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.label, Counted):
            if self.value:
                raise ValueError("A Kpi counting things takes its figure from its Counted, and no value.")
            count = self.label
            object.__setattr__(self, "label", count.words)
            object.__setattr__(self, "value", count.figure)
            object.__setattr__(self, "is_zero", self.is_zero or not count.count)
        if isinstance(self.value, str):
            _short(words_and_tone(self.value)[0], "Kpi")
        if self.detail_url and not (isinstance(self.detail, str) and self.detail):
            raise ValueError("Kpi detail_url needs a detail of words: a link is said by its words, one line.")


@display
class Insight:
    """A reading, what it means, and the next action: the card
    ``partials/_insight_grid.html`` draws, every field of it.

    Provided by the host so a surface needing decision support does not
    restate the card markup or re-map its own status names onto styling. What
    needs a person goes on the queue as a ``Finding``.
    """

    status: Tone
    eyebrow: str
    title: str
    value: str
    body: str
    action: str = ""
    url: str = ""


class RowLink(Protocol):
    """What a row reads of the thing it names: an ``EntityLink`` fills it.

    Named by its shape, as ``RowAction`` is, so a card's items stay clear of
    the link builder and what it reads.
    """

    @property
    def label(self) -> str:
        """The words the link is drawn with."""

    @property
    def url(self) -> str:
        """Where it leads."""

    @property
    def external(self) -> bool:
        """Whether it leads out of HQ."""

    @property
    def kind_label(self) -> str:
        """What kind of thing it leads to, in words."""


class RowAction(Protocol):
    """What a row reads of an action it ends with: a ``PageAction`` fills it.

    Named by its shape rather than imported, so a card's items stay clear of
    the page machinery behind ``pages``.
    """

    @property
    def label(self) -> str:
        """The words its button is drawn with."""

    @property
    def url(self) -> str:
        """Where it sends."""

    @property
    def method(self) -> str:
        """The HTTP method it sends with."""

    @property
    def refusal(self) -> str:
        """Why it cannot be pressed now, "" while it can."""


@display
class RowTitle:
    """A row's record named in words: its title, and the page it opens."""

    title: str
    url: str = ""
    # Leaves HQ. Rendered so the operator knows before they click, and so a
    # linked page cannot reach back through window.opener.
    external: bool = False


@display
class Badge:
    """A row's state, in words and their tone, so state is never color alone."""

    text: RequiredText
    tone: Tone = Tone.NEUTRAL

    def __post_init__(self) -> None:
        holds_something(self)


@display
class ListRow:
    """One line of a compact record list: what it is, and when.

    The shape ``partials/_record_list.html`` renders, so history panels, queues
    and "latest N" lists read the same everywhere and a change to the row lands
    everywhere at once. A row is for records that speak for themselves; one
    that needs interpreting belongs in ``_insight_grid.html``.
    """

    # The record the row names: in words (``RowTitle``), or as the entity it
    # is, drawn as every mention of one is, so the name opens its page or, on
    # that page, stands as plain text.
    named: RowLink | RowTitle
    # Inline after the title, muted: the one fact that distinguishes this row.
    detail: str = ""
    # Trailing, right-aligned, in words: a duration, a measure, "Due Oct 3".
    # Kept short: it is scanned.
    meta: str = ""
    state: Badge | None = None
    # When the record happened, after ``meta``: a value, so the row says it
    # in HQ's time words as the day it fell on, the moment itself on hover.
    at: date | None = None
    # What can be done to the record from its row, last on the line, each a
    # ``PageAction``: a link to a page, or a POST through ``button`` ("Move up", "Delete"). A
    # glyph's ``title`` names it aloud.
    actions: tuple[RowAction, ...] = ()
    # A project's category key ("homelab"), drawn as its color before the
    # title; ``detail`` says it in words, since color is never alone.
    category: str = ""
    # Where a search found the record, under its line: the record's own text
    # in runs, each with whether it is the match, which is marked. Quoted as
    # the record holds it, so it is not held to words.
    snippet: tuple[tuple[str, bool], ...] = field(default=(), metadata=QUOTED)
    # The words a place is known by besides its name, each a chip after its
    # line: a machine's state, the abilities of a connection a search matched.
    chips: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A line that repeats what the row already says says nothing.
        if restates(self.detail, self.title):
            object.__setattr__(self, "detail", "")
        snippet = "".join(text for text, _ in self.snippet)
        if not any(matched for _, matched in self.snippet) and (
            restates(snippet, self.title) or restates(snippet, self.detail)
        ):
            object.__setattr__(self, "snippet", ())

    @property
    def link(self) -> RowLink | None:
        """The entity the row names, or None for one named in words."""

        return None if isinstance(self.named, RowTitle) else self.named

    # What the row says, read off ``named`` and ``state`` where a record of
    # it is written out whole (``answers.domain.InsightRowPart``).
    @property
    def title(self) -> str:
        return self.named.title if isinstance(self.named, RowTitle) else self.named.label

    @property
    def url(self) -> str:
        return self.named.url

    @property
    def status(self) -> Tone | Literal[""]:
        return self.state.tone if self.state else ""

    @property
    def badge(self) -> str:
        return self.state.text if self.state else ""


@display
class TimelineItem:
    """One dated event in the host-owned planning horizon.

    Plugins emit meaning; HQ owns chronology, accessibility, responsive layout,
    and state styling. The date remains a real ``date`` until the template so
    callers cannot accidentally sort display strings such as "Nov 1".
    """

    when: date
    title: str
    detail: str = ""
    url: str = ""
    status: Tone = Tone.NEUTRAL
    badge: str = ""


@display
class Timeline:
    """A chronological, dependency-free planning surface, its items counted
    as ``noun`` (``nouns`` for many where a rule cannot spell it)."""

    title: str
    description: str
    items: tuple[TimelineItem, ...]
    noun: str = "event"
    nouns: str = ""

    def __post_init__(self) -> None:
        ordered = tuple(sorted(self.items, key=lambda item: (item.when, item.title)))
        if ordered != self.items:
            raise ValueError("Timeline items must be sorted chronologically.")
        object.__setattr__(self, "nouns", counted_forms(self.noun, self.nouns or None)[1])

    @property
    def counted(self) -> str:
        """How many items it holds, in its noun: "4 terms"."""

        return counted(len(self.items), self.noun, self.nouns)
