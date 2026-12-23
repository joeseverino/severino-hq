"""A value a page shows is words, refused at construction when it is not.

Every view model a caller hands HQ to draw is declared with ``@display``, a
frozen dataclass whose ``__post_init__`` runs ``said_in_words`` first, so a
stamp, a dumped record or a field's name fails where it was built, with the
builder in the traceback. Every such refusal is answered by ``refused``,
which on a served page logs it and shows the value instead.
"""

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import MISSING, dataclass, field as dataclass_field, fields
from enum import Enum
from functools import cache
from types import UnionType
from typing import Any, Literal, Union, dataclass_transform, get_args, get_origin

from django.conf import settings
from django.db import models

from .quoted import Quoted, own_words

logger = logging.getLogger("severino.print")

# What only a machine writes, by what it is.
MACHINE_TEXT = {
    "a date-time stamp": re.compile(r"\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}|\A\d{4}-\d{2}-\d{2}\Z"),
    "a dumped record": re.compile(r"\{'[^']*': "),
    "a dumped list": re.compile(r"\[(?:'[^']*'|\{)"),
    "a bare flag": re.compile(r"(?<![\w-])(?:True|False)(?![\w-])"),
    "an image digest": re.compile(r"\bsha(?:256|384|512):[0-9a-f]{8,}"),
    "markup": re.compile(r"<[a-z][\w-]*[\s/>]|(?<![\w-])[a-z][\w-]*=\"[^\"]*\""),
}
# A field's metadata when it quotes a record's own text (a search match): a
# person or a provider wrote it, and a page shows it as they did.
QUOTED: Mapping[str, bool | str] = frozendict({"quoted": True})


class Code(str):
    """What a machine wrote that a reader reads or copies exactly (an image
    reference, a digest, a path), drawn in the code face, never in words."""

    __slots__ = ()


def quoted_when(flag: str) -> Mapping[str, bool | str]:
    """``QUOTED`` whenever its view's ``flag`` is set: a readout's words."""

    return frozendict({"quoted": flag})


class QuotedCharField(models.CharField):
    """A column of text a person wrote outside HQ (a vault doc's title, a
    writeup's), read back from the database as ``Quoted``."""

    def from_db_value(self, value: str | None, _expression: Any, _connection: Any) -> str | None:
        return None if value is None else Quoted(value)

    def deconstruct(self) -> Any:
        # Stored as any CharField: how it is read back changes no column.
        name, _path, args, kwargs = super().deconstruct()
        return name, "django.db.models.CharField", args, kwargs


# A field's name as code writes it, where its label belongs.
_KEY = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")


def _machine_text(text: str, *, label: bool = False) -> str:
    """What a machine wrote in ``text``, named, or "" when it is words.

    A ``label`` (a heading, a fact's name) is also refused as a snake_case key.
    What a person wrote outside HQ (``Quoted``) is words, alone or as a part
    of a sentence that says it, and ``Code`` is drawn as code.
    """

    if isinstance(text, Quoted | Code):
        return ""
    ours = own_words(text)
    for name, shape in MACHINE_TEXT.items():
        if found := shape.search(ours):
            return f"{name}, {found.group(0)!r}"
    return "a field's name" if label and _KEY.fullmatch(text) else ""


def reads_as_words(text: str) -> bool:
    """Whether a page may show ``text`` as words of HQ's own."""

    return not _machine_text(text)


def in_words(text: str, where: str, *, label: bool = False) -> None:
    """Refuse ``text``, held at ``where``, when a machine wrote in it (``refused``)."""

    if found := _machine_text(text, label=label):
        refused(
            f"{where} carries {found}: say it in words. Got {text!r}.",
            f"{where} carries {found.split(',')[0]}: say it in words.",
        )


@cache
def _members_of(kind: type) -> tuple[tuple[str, type[Enum], bool], ...]:
    """Each field of ``kind`` typed by an enum: its name, the enum, and
    whether it may be empty instead (typed ``Tone | Literal[""]``)."""

    typed = []
    for field in fields(kind):
        if isinstance(field.type, type) and issubclass(field.type, Enum):
            typed.append((field.name, field.type, False))
            continue
        options = get_args(field.type) if isinstance(field.type, UnionType) or get_origin(field.type) is Union else ()
        enums = [option for option in options if isinstance(option, type) and issubclass(option, Enum)]
        if len(enums) == 1 and len(options) == 2 and Literal[""] in options:
            typed.append((field.name, enums[0], True))
    return tuple(typed)


def as_members(view: Any) -> None:
    """Hold each field of ``view`` typed by an enum to one of its members.

    A member's value (``"good"`` for ``Tone.GOOD``) is taken and turned into
    the member as the view is built, so a caller may write either, and a word
    the enum does not have fails where it was written.
    """

    kind: type = type(view)
    for name, enum, or_empty in _members_of(kind):
        value = getattr(view, name)
        if isinstance(value, enum) or (or_empty and value == ""):
            continue
        try:
            member = enum(value)
        except ValueError:
            empty = " or empty" if or_empty else ""
            raise ValueError(
                f"{type(view).__name__}.{name} is one of {', '.join(map(str, enum))}{empty}; got {value!r}."
            ) from None
        object.__setattr__(view, name, member)


def said_in_words(view: Any) -> None:
    """Refuse a view model whose text a machine wrote, or a value that is not text.

    A field typed ``str`` holds a str, a flag is only a field typed ``bool``
    (or ``bool | None``, a flag that may be unknown),
    and each str a field holds, in a tuple too, is words. A field named
    ``label`` or ``…_label`` is a label, and one named ``url`` or ``…_url``
    an address, which may name a moment as data does. A field marked ``QUOTED``, or
    ``quoted_when`` its flag is set, holds a record's own text, shown as it
    was written, so it is not held to words, nor is ``Quoted`` text in any
    field. A field typed by an enum holds its member (``as_members``).
    """

    as_members(view)
    kind: type = type(view)
    for field in _fields_of(kind):
        value = getattr(view, field.name)
        # A field left at its default holds what its type was checked with once.
        if value is not field.default:
            _said(value, field, view)


def _said(value: Any, field: _Field, view: Any = None) -> None:
    """``said_in_words`` of one field's ``value``, of ``view`` where its words
    are quoted by a flag of the view's."""

    held = field.holds is None or isinstance(value, field.holds)
    if not held or (isinstance(value, bool) and not field.flag):
        refused(
            f"{field.where} is words; got {value!r}.",
            f"{field.where} holds a {type(value).__qualname__} where it holds words",
        )
    if field.quoted is True or (field.quoted and view is not None and getattr(view, field.quoted)):
        return
    # An empty str, a flag or None holds no words, and most optional
    # fields hold one; its type was checked above.
    if value is None or isinstance(value, bool) or (type(value) is str and not value):
        return
    _check_text(value, field)


@dataclass(frozen=True, slots=True)
class _Field:
    """What ``said_in_words`` asks of one field, read from its declaration."""

    name: str
    where: str
    # The classes a field typed ``str`` (or ``str | Absent``) holds; None for any other.
    holds: tuple[type, ...] | None
    flag: bool
    quoted: bool | str
    label: bool
    # Its declared default, held to words once with its type; ``MISSING`` for none.
    default: Any = MISSING


@cache
def _fields_of(kind: type) -> tuple[_Field, ...]:
    """Each field of ``kind`` as ``said_in_words`` checks it, read once per type."""

    planned = []
    for field in fields(kind):
        union = isinstance(field.type, UnionType) or get_origin(field.type) is Union
        options = get_args(field.type) if union else (field.type,)
        bare = [get_origin(option) or option for option in options]
        holds = tuple(each for each in bare if isinstance(each, type)) if str in options else None
        planned.append(
            _Field(
                field.name,
                f"{kind.__name__}.{field.name}",
                holds,
                bool in options and str not in options,
                field.name.endswith("url") or field.metadata.get("quoted", False),
                field.name.endswith("label"),
                field.default,
            )
        )
        if field.default is not MISSING:
            _said(field.default, planned[-1])
    return tuple(planned)


def refused(said: str, logged: str, error: type[Exception] | Exception = ValueError) -> None:
    """The one answer to a value built or printed in a shape no page may show,
    and to a part of a page that raised ``error``.

    Where a developer sees it (``SEVERINO_STRICT_PRINT``), it raises ``error``
    with ``said`` where it was built, or the error raised with ``said`` noted
    on it. On a served page, a value HQ did not write (a host's message, a
    registry's answer, an extension's data) never takes the page down, so it
    is shown as it is and ``logged`` says where, never what. An error raised
    is logged with its traceback, which HQ keeps as its request's server error
    (``server_errors``).
    """

    if not settings.SEVERINO_STRICT_PRINT:
        logger.error(logged, exc_info=error if isinstance(error, Exception) else None, extra={"event": "print.refused"})
        return
    if not isinstance(error, Exception):
        raise error(said)
    error.add_note(said)
    raise error


def _check_text(value: Any, field: _Field) -> None:
    """Hold each str in ``value`` to words, in a tuple too, or in a run its
    field declares beside text (a ``labels.Listed``)."""

    if isinstance(value, str):
        in_words(value, field.where, label=field.label)
    elif isinstance(value, tuple) or (type(value) in (field.holds or ()) and isinstance(value, Iterable)):
        for item in value:
            _check_text(item, field)


@dataclass_transform(frozen_default=True, field_specifiers=(dataclass_field,))
def display(cls: type[Any] | None = None, /, *, kw_only: bool = False) -> Any:
    """A frozen dataclass whose values are said in words: slotted, or
    keyword-only for a base whose subclasses add required fields."""

    def make(cls: type[Any]) -> type[Any]:
        own = cls.__dict__.get("__post_init__")
        # A subclass of a display type inherits its check.
        if own is not None or not hasattr(cls, "__post_init__"):
            cls.__post_init__ = _checked(own)
        return dataclass(frozen=True, slots=not kw_only, kw_only=kw_only)(cls)

    return make if cls is None else make(cls)


def _checked(own: Callable[[Any], None] | None) -> Callable[[Any], None]:
    def __post_init__(self: Any) -> None:
        said_in_words(self)
        if own is not None:
            own(self)

    return __post_init__
