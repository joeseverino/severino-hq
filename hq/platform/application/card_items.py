"""What a card lists, as data: figures, readings and rows.

Each is the shape one shared part draws (a band of facts,
``_insight_grid.html``), which
``hq_sdk.ui`` exports so an extension fills the same part the host does.
"""

import re
from dataclasses import KW_ONLY
from typing import TYPE_CHECKING, Literal

from .display_words import display, refused
from .labels import Listed, dotted, prose, restates
from .tone import Phrase, Tone, words_and_tone
lazy from .ui import agreed, counted_forms, ended, unended

if TYPE_CHECKING:
    from .entity_links import EntityLink
    from .tables import Said


@display
class Counted:
    """A number of things and their words for one and for many: the label of a
    figure that counts, which agrees with it ("1 Draft", "3 Drafts").

    ``many`` may be left out for a single regular noun, as ``counted`` allows.
    """

    count: int
    one: str
    many: str = ""
    _: KW_ONLY

    def __post_init__(self) -> None:
        object.__setattr__(self, "many", counted_forms(self.one, self.many or None)[1])

    @property
    def words(self) -> str:
        return agreed(self.count, self.one, self.many)

    @property
    def figure(self) -> str:
        return f"{self.count:,}"


# The one line under a fact's value: words, a run of parts, code or a link.
type Reason = str | Listed[str] | EntityLink


@display
class Answer:
    """A fact's value as a domain object hands it to a ``Fact``:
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
    each: tuple[Said, ...] = ()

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
        if re.search(r"[.:;!?](?:\s|\Z)", self.short):
            refused(
                f"Answer({self.short!r}) is a sentence: its reason belongs in the line under it.",
                "An answer's short is a sentence: its reason belongs in the line under it.",
            )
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
        return prose(*map(ended, (self.short, *reasons))) if reasons else self.short

    def beside(self, label: str) -> str:
        """It as a row's one line says it after ``label``: its short, or, where
        that asks something of a reader, each thing it counts, which the count would hide."""

        listed = self.each if self.tone else ()
        return f"{label}: {', '.join(unended(str(each)) for each in listed)}" if listed else f"{label} {self.short}"

    @property
    def worded(self) -> tuple[str | Listed[str], ...]:
        """Its line where it is words, none where it is a link."""

        return tuple(line for line in self.because if isinstance(line, str | Listed))


def _spoken(phrase: str | Listed[str]) -> tuple[str | Listed[str], Tone | Literal[""]]:
    """What a phrase says and its tone: a run's the first of its parts that has one."""

    if isinstance(phrase, Listed):
        spoken = [words_and_tone(part) for part in phrase]
        return Listed(*(words for words, _ in spoken)), next((tone for _, tone in spoken if tone), "")
    return words_and_tone(phrase)


@display
class Insight:
    """A reading, what it means, and the next action: the card
    ``partials/_insight_grid.html`` draws, every field of it.

    Provided by the host so a surface needing decision support does not
    restate the card markup or re-map its own status names onto styling. What
    needs a person goes in Notifications as a ``Finding``.
    """

    status: Tone
    eyebrow: str
    title: str
    value: str
    body: str
    action: str = ""
    _: KW_ONLY
    url: str = ""
