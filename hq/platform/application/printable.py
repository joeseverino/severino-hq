"""What a page may print: text, markup or a number.

Django prints a value with ``str()``, so a value its builder never put in words
reaches the page as Python spells it. Markup, text, a number that is not a flag,
a UUID and a path print; anything else is refused, and its builder says it in
words (``moments.when``, an ``absence.Absent``, a count, a name). How a refusal is
answered in each setting is ``refused``'s.
"""

import re
from collections.abc import Iterable, Mapping
from enum import Enum
from html import escape
from numbers import Number
from pathlib import PurePath
from typing import Any
from uuid import UUID

from django.utils.functional import Promise
from django.utils.html import (
    conditional_escape,
    format_html as django_format_html,  # noqa: TID251 - the one place HQ's hands on to Django's
)
from django.utils.safestring import SafeString, mark_safe

from . import display_words
from .absence import DoesNotApply
from .ui import ended


class Unprintable(TypeError):
    """A page was handed a value that is neither text nor a number."""


def refusal(value: object) -> str | None:
    """Why ``value`` cannot be printed as it is, or None when it can."""

    # Text first: nearly every value a page prints is a str.
    if isinstance(value, (str, Promise)) or hasattr(value, "__html__"):
        return None
    if isinstance(value, bool):
        return "a flag"
    # Each has one written form; a str or int enum member is one of these.
    if isinstance(value, (Number, UUID, PurePath)):
        return None
    if value is None:
        return "None"
    kind = f"{type(value).__module__}.{type(value).__qualname__}"
    return f"an enum member ({kind})" if isinstance(value, Enum) else f"a {kind}"


def refused(reason: str, where: str) -> str:
    """The mark for a missing value, in place of one ``where`` could not print;
    raises ``Unprintable`` instead where strict printing holds."""

    said = f"{where} printed {ended(reason)} A page shows text or a number: say it in words where it is built."
    display_words.refused(said, said, Unprintable)
    # Text, not markup: the value may stand in an attribute.
    return DoesNotApply().words


def admitted(value: Any, where: str = "A template") -> Any:
    """``value`` when it may be printed; otherwise what ``refused`` makes of it."""

    reason = refusal(value)
    return value if reason is None else refused(reason, where)


def printed(value: Any) -> SafeString:
    """``value`` as a page prints it: admitted, then escaped unless it is markup."""

    # Nearly every value is text, which Django's escape would first look over for a lazy one.
    if isinstance(value, str) and not hasattr(value, "__html__"):
        return SafeString(escape(value))
    return conditional_escape(admitted(value))


# What ends one piece of a name (a hostname, an address, a path, a URL) with
# another after it. No engine breaks a line there by itself. A dot ends one
# only where another follows in its run, so a hostname keeps its last two
# labels together and a file its extension. A clock's colon ends nothing, nor
# does what ends a name's first few letters (`tcp:`, `tag:`, `https://`), which
# say nothing on a line of their own, or a number's first digits; a hostname's
# first label does, however short, since a box too narrow for the name would
# otherwise break it inside a word.
SEAM = re.compile(
    r"((?<=\S{5}[^\s/.:])[/.:]*[/:](?!\d\d(?::\d\d)?\s[AP]M)"
    r"|(?:(?<=\S{5}[^\s/.:])|(?<=[^\W\d_]{2}))\.(?=[^\s/.:]+\.[^\s/.:]))(?=[^\s/:])"
)


def code_html(text: str) -> SafeString:
    """Text a reader copies: one word (an address, an id) breaks as a name
    does, several between themselves, so a flag, a path or a hostname stays whole."""

    return printed(text) if " " in text else name_html(text)


def name_html(name: object) -> SafeString:
    """A name as a page prints it, with a place for a line to break
    (``<wbr>``) at each ``SEAM`` inside it. The shared
    drawers of a name call it (a command's partial as ``|seamed``). Markup is left as it is."""

    said = printed(name)
    return said if hasattr(name, "__html__") else mark_safe(SEAM.sub(r"\1<wbr>", said))  # noqa: S308 - escaped above


def format_html(format_string: str, *args: Any, **kwargs: Any) -> SafeString:
    """Django's ``format_html``, each value it prints held to what a page may print."""

    return django_format_html(
        format_string, *map(admitted, args), **{name: admitted(value) for name, value in kwargs.items()}
    )


def format_html_join(sep: str, format_string: str, args_generator: Iterable) -> SafeString:
    """Django's ``format_html_join``, each value held as ``format_html`` holds it."""

    return mark_safe(  # noqa: S308 - each piece is format_html's, the separator escaped
        conditional_escape(sep).join(
            format_html(format_string, **args) if isinstance(args, Mapping) else format_html(format_string, *args)
            for args in args_generator
        )
    )
