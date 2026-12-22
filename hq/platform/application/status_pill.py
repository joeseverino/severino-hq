"""A state drawn as a pill, or its words in its tone: the one way Python and
`{% status %}` draw one, so every state reads alike wherever it stands.
`lint:file-rules` refuses a pill or tone class written by hand in any shipped
template.
"""

from typing import Literal, get_args

from django.template.loader import render_to_string
from django.utils.safestring import SafeString, mark_safe

from hq.platform.application.printable import format_html, printed

from .labels import capfirst
from .page_parts import html_attributes
from .tone import Phrase, Tone, Toned, tone_of

# Whose ink a dotted status's words take: its tone's, or the text around it.
Ink = Literal["tone", "context"]
INKS = frozenset(get_args(Ink))


def _toned(tone_class: str) -> Tone:
    """The tone a state's words take without their pill: no tone is neutral,
    and a word that is no tone is refused."""

    try:
        return Tone(tone_class or Tone.NEUTRAL)
    except ValueError:
        raise ValueError(
            f"A status without its pill is drawn in a tone, one of {', '.join(Tone)}; got {tone_class!r}."
        ) from None


def _form(tone_class: str, *, pill: bool, chip: bool, dot: bool, ink: Ink) -> str:
    """The classes of the form a status takes: a chip, its words in its tone
    (after a dot or an icon, the words in the ink around them when ``ink`` is
    "context"), or a pill."""

    if chip:
        return "tag"
    toned = _TONE_CLASSES[_toned(tone_class)]
    if dot and ink == "context":
        return f"toned {toned} toned-dot toned-ink-context"
    if dot:
        return f"toned {toned} toned-dot"
    if ink == "context":
        return f"toned {toned} toned-ink-context"
    if not pill:
        return f"toned {toned}"
    return f"pill {toned}"


def pilled(
    parts: tuple[object, ...], *, pill: bool = True, chip: bool = False, dot: bool = False, icon: str = ""
) -> bool:
    """Whether a status is drawn as a pill: one ``Toned`` member, as nothing else may be."""

    said = [part for part in parts if part not in (None, "")]
    return pill and not (chip or dot or icon) and len(said) == 1 and isinstance(said[0], Toned)


def refuse_mixed(*, tone: object, chip: bool, dot: bool, ink: str, icon: str, shown: bool) -> None:
    """Refuse options no one form takes together: a toned chip, a mark beside
    a dot, context ink with neither a dot nor a mark, unshown words with no
    mark to stand for them."""

    if chip and (tone or dot):
        raise ValueError("A chip is a neutral name, never a state: it takes no tone and no dot.")
    if icon and (dot or chip):
        raise ValueError("An icon stands where a dot would, before a state's words: never beside a dot or a chip.")
    if not shown and not icon:
        raise ValueError("A state's words go unshown only where its icon stands for them: shown=False beside icon=.")
    if ink not in INKS or (ink == "context" and not (dot or icon)):
        raise ValueError(
            f'ink is one of {", ".join(sorted(INKS))}, and "context" only beside dot=True or an icon; got {ink!r}.'
        )


def status_pill(
    *parts: object,
    css: str = "",
    href: str = "",
    title: str = "",
    tip: str = "",
    pill: bool = True,
    chip: bool = False,
    dot: bool = False,
    ink: Ink = "tone",
    icon: str = "",
    shown: bool = True,
    **data: object,
) -> SafeString:
    """A state: ``parts`` its words, the first in sentence case, its color
    the first's own, a ``Toned`` member's or a ``Phrase``'s, so a state is
    only ever drawn in the tone of its words.

    One ``Toned`` member is drawn as its pill, so a pill holds only a declared
    state; other words, and the member with ``pill=False``, are drawn in that
    color alone. ``dot=True`` draws them after a
    steady dot, ``icon`` after a mark (partials/_icon.html), and
    ``ink="context"`` leaves the words in the surrounding ink so only the dot
    or mark is toned. ``shown=False`` beside an icon draws the mark alone,
    its words said only to a screen reader. ``chip=True`` draws a record's
    name in no tone and its own case.
    """

    if stray := next((name for name in data if not name.startswith("data_")), ""):
        raise TypeError(f"status_pill() takes no {stray}=: its tone is its words', a Phrase or a Toned member")
    lead = "" if chip or not parts else parts[0]
    tone: str | Toned = lead if isinstance(lead, Toned) else lead.tone if isinstance(lead, Phrase) else ""
    words = [part.label if isinstance(part, Toned) else part for part in parts if part not in (None, "")]
    if words and not chip:
        words[0] = capfirst(words[0])
    if isinstance(lead, Phrase) and not tone and not (href or dot or icon or tip or title or css or data):
        # Words that carry no tone are words.
        return printed(" ".join(map(str, words)))
    refuse_mixed(tone=tone, chip=chip, dot=dot, ink=ink, icon=icon, shown=shown)
    pill = pilled(parts, pill=pill, chip=chip, dot=dot, icon=icon)
    label = mark_safe(" ".join(map(printed, words)))  # noqa: S308 - each word is escaped by printed
    if pill or chip:
        # The words a box of their own inside the pill or chip, the one its
        # line cuts (cuts.css), so it keeps its baseline on the line.
        label = format_html('<span class="status-words">{}</span>', label)
    if not shown:
        label = format_html('<span class="visually-hidden">{}</span>', label)
    if icon:
        # Stripping the part's markup makes it a plain string again.
        mark = mark_safe(render_to_string("partials/_icon.html", {"name": icon}).strip())  # noqa: S308 - the icon part's own markup
        label = format_html("{} {}", mark, label)
    classes = _form(tone_of(tone), pill=pill, chip=chip, dot=dot, ink=ink)
    if not shown:
        classes = f"{classes} toned-alone"
    if css:
        classes = f"{classes} {css}"
    attributes = [("class", classes)]
    if href:
        attributes.append(("href", href))
    if title:
        attributes.append(("title", title))
    if tip:
        attributes += [("tabindex", "0"), ("data-tip", tip)]
    attributes += [(f"data-{name.removeprefix('data_').replace('_', '-')}", str(value)) for name, value in data.items()]
    element = "a" if href else "span"
    return format_html("<{}{}>{}</{}>", element, html_attributes(dict(attributes)), label, element)


# Each written whole, so the stylesheet's usage check finds it: the class
# that sets a part's tone roles (tokens.css), a pill's and a frame's alike.
_TONE_CLASSES = {
    Tone.GOOD: "tone-good",
    Tone.ATTENTION: "tone-attention",
    Tone.SERIOUS: "tone-serious",
    Tone.NEUTRAL: "tone-neutral",
}


def tone_class(tone):
    """``class="frame {{ tone|tone_class }}"``: the class that sets a part's
    tone roles (``--tone-mark`` and kin) to a state's tone, for a frame or a line drawn in the color the
    state's `{% status %}` takes: no tone is neutral, and a word that is no
    tone is refused, as a status's is."""

    return _TONE_CLASSES[_toned(str(tone or ""))]
