"""How a thing stands, in the one vocabulary every page, finding and answer says it in.

A module of its own, imported by nothing of HQ's, so every view model can type
a field by it; ``ui`` and ``hq_sdk.ui`` export it.
"""

from collections import Counter
from collections.abc import Iterable
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self, cast

from django.db.models.enums import ChoicesType, TextChoices

lazy from .display_words import Code
lazy from .quoted import Quoted, own_words


class Tone(StrEnum):
    """How a thing stands, most severe first.

    Every surface that shows state draws from it, so a state looks the same
    everywhere. It is always drawn with its words, so state is never carried
    by color alone: a chart's series that is a state takes its tone
    (``drawings.SeriesColor``) beside its name in the legend. Unread is neutral.
    """

    SERIOUS = "serious"
    ATTENTION = "attention"
    NEUTRAL = "neutral"
    GOOD = "good"

    @property
    def rank(self) -> int:
        """Its place in the order, the most severe 0."""

        return _ORDER.index(self)

    @property
    def urgency(self) -> Urgency:
        """How urgent, as a queue card's pill says it."""

        return _URGENCY[self]

    @property
    def acted_on(self) -> bool:
        """Whether someone has to act: serious or attention, never context."""

        return self in (Tone.SERIOUS, Tone.ATTENTION)

    @classmethod
    def worst(cls, tones: Iterable[str], default: Tone | None = None) -> Tone:
        """The most severe of ``tones``, or ``default`` (good) when there are none."""

        return min((cls(tone) for tone in tones), key=lambda tone: tone.rank, default=default or cls.GOOD)


class Toned(StrEnum):
    """One subject's states (a machine's presence, a container's), each member
    declared beside the tone it is drawn in, ``ONLINE = "online", Tone.GOOD``.

    Its value is the words it is said in, so ``{% status machine.state %}``
    draws a state as its label in its tone and no page spells either. A state
    one subject shares with another is declared as that one's member,
    ``DRIFTED = ResourceState.DRIFTED``, so the two cannot disagree.
    """

    tone: Tone

    def __new__(cls, value: str, tone: Tone | None = None) -> Toned:
        member = str.__new__(cls, value)
        member._value_ = str(value)
        member.tone = tone or cast(Toned, value).tone
        return member

    @property
    def label(self) -> str:
        """The words it is said in."""

        return self.value


# The metaclass Python derives from the bases anyway, written out because
# CodeQL cannot derive it through two enum bases and reads the class as a
# plain ``type``, so every loop over a member set would be reported.
def tone_of(tone: str | Toned) -> str:
    """The tone a state is drawn in: a subject's state (``Toned``: a
    machine's, a declared resource's) its own, else a ``Tone`` by its value,
    else none. A word that is neither (a model's "archived") is refused, so a
    pill's color is only ever one of the four tones."""

    if isinstance(tone, Toned):
        return tone.tone
    if not tone:
        return ""
    try:
        return Tone(tone)
    except ValueError:
        raise ValueError(
            f"A status is drawn in a Tone ({', '.join(Tone)}) or a Toned state; got {tone!r}. "
            "Declare its subject's states as a Toned enum (TonedChoices for a model's) and pass the member."
        ) from None


class Phrase(str):
    """Words in the tone they carry, as a ``Toned`` member is a declared
    state in its own: a figure that is itself a change, a count that asks
    something of a reader. Words everywhere, so the tone cannot be handed on
    apart from them. Words whose case is their own (a ``Code`` version, a
    ``Quoted`` text) keep that kind in ``as_written``, words that say a
    number (a ``Figure``) keep it in ``figure``, and a sentence that says
    ``Quoted`` text keeps in ``ours`` what it says besides (``own_words``)."""

    tone: Tone | Literal[""]
    as_written: bool
    figure: Decimal | float | int | None
    ours: str | None

    def __new__(
        cls,
        words: str,
        tone: str = "",
        *,
        as_written: bool = False,
        figure: Decimal | float | None = None,
        ours: str | None = None,
    ) -> Self:
        made = str.__new__(cls, words)
        made.tone = cast(Tone | Literal[""], tone_of(tone))
        made.as_written = as_written or isinstance(words, Code | Quoted) or bool(getattr(words, "as_written", False))
        made.figure = getattr(words, "figure", figure)
        kept = own_words(words) if ours is None else ours
        made.ours = None if kept == str.__str__(words) else kept
        return made


def words_and_tone(said: str) -> tuple[str, Tone | Literal[""]]:
    """What ``said`` says and the tone it says it in: plain words none, a
    ``Phrase`` or a ``Toned`` state its own."""

    if isinstance(said, Toned):
        return said.label, said.tone
    if isinstance(said, Phrase):
        return str(said), said.tone
    return said, ""


class TonedChoices(TextChoices, Toned, metaclass=ChoicesType):  # type: ignore[misc]  # mypy counts a base enum with no members as a second data type, which Python takes
    """A model field's stored states, each declared with its tone between its
    value and its label, ``ARCHIVED = "archived", Tone.NEUTRAL, "Archived"``,
    so the column's choices and the color its pill takes are one declaration.

    Its ``label`` is the field's display, which ``{% status %}`` says.
    """


class Urgency(Toned):
    """How urgent a thing is, each tone's word, and a notice's, which is news
    rather than urgency, declared first so a neutral tone's word is a note."""

    NOTICE = "Notice", Tone.NEUTRAL
    URGENT = "Urgent", Tone.SERIOUS
    NEEDS_ATTENTION = "Needs attention", Tone.ATTENTION
    NOTE = "Note", Tone.NEUTRAL
    FINE = "Fine", Tone.GOOD

    @classmethod
    def of(cls, tone: str, *, notice: bool) -> Urgency:
        """How urgent a thing of ``tone`` reads: a notice as news, whatever its tone."""

        return cls.NOTICE if notice else Tone(tone).urgency

    @property
    def counted(self) -> tuple[str, str]:
        """Its words after a count of one and of many, as ``ui.counted`` takes
        them: "1 needs attention", "3 need attention"."""

        return self.lower(), _MANY[self]


class Severity(Toned):
    """How severe an advisory or an alert says it is, in its source's word."""

    CRITICAL = "Critical", Tone.SERIOUS
    EXTREME = "Extreme", Tone.SERIOUS
    HIGH = "High", Tone.SERIOUS
    SEVERE = "Severe", Tone.SERIOUS
    MEDIUM = "Medium", Tone.ATTENTION
    MODERATE = "Moderate", Tone.ATTENTION
    LOW = "Low", Tone.NEUTRAL
    MINOR = "Minor", Tone.NEUTRAL
    UNRATED = "Unrated", Tone.NEUTRAL

    @classmethod
    def of(cls, word: object) -> Severity:
        """The severity a source's word names, in any case; unrated for any other."""

        return next((each for each in cls if each.lower() == str(word or "").lower()), cls.UNRATED)


class Tally(Counter[str]):
    """A list's summary: how many of its rows stand in each state they are
    drawn in, counted once where the list is derived, so its page, the API and
    MCP read one count. ``toned`` and ``tones`` read each state's tone."""

    def toned(self, *tones: Tone) -> int:
        """How many rows are drawn in one of ``tones``."""

        return sum(count for state, count in self.items() if tone_of(state) in tones)

    @property
    def tones(self) -> dict[str, int]:
        """How many rows are drawn in each tone, most severe first, a tone none draws left out."""

        return {tone: count for tone in Tone if (count := self.toned(tone))}

    def drawn[S: str](self, states: Iterable[S]) -> tuple[tuple[int, S], ...]:
        """(count, state) for each of ``states`` some row stands in, in their order."""

        return tuple((self[state], state) for state in states if self[state])


# The tone work under way is said in: a run while it runs, and each of its tasks while it does.
UNDER_WAY = Tone.GOOD

_ORDER = tuple(Tone)
_URGENCY = {urgency.tone: urgency for urgency in Urgency}
# Each urgency's words after a count of more than one.
_MANY = {
    Urgency.NOTICE: "notices",
    Urgency.URGENT: "urgent",
    Urgency.NEEDS_ATTENTION: "need attention",
    Urgency.NOTE: "notes",
    Urgency.FINE: "fine",
}
