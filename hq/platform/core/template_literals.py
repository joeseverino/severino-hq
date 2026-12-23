"""A value a template writes as a tag's literal is read as the template compiles.

A filter's or a tag's parameter declares how what a page writes is read,
once, on its annotation: a ``Reads`` function, or the values a ``Literal`` or
an enum names. ``reading`` reads each argument through it on every call, and
the compile function of each ``Part`` reads each literal its tag is written
with through the same function, so a form or a choice written wrong is refused
before any page draws it.
"""

import functools
import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from itertools import chain
from types import UnionType
from typing import Annotated, Any, Literal, Union, cast, get_args, get_origin, get_type_hints

from django.template import TemplateSyntaxError
from django.template.base import FilterExpression, Variable

type Reader = Callable[[Any], Any]

# What a literal is, read where Django leaves a word for render time.
_WORDS = {"True": True, "False": False, "None": None}


@dataclass(frozen=True)
class Reads:
    """An annotation's marker: the function that reads what a page writes for
    the parameter, answering what the function takes and raising ValueError
    (or TemplateSyntaxError) on what it refuses."""

    read: Reader


def choices_of(annotation: Any) -> tuple[object, ...]:
    """The values a field or parameter typed ``annotation`` holds, when the
    type names them all (a ``Literal``, an enum, a union of those); else none."""

    if get_origin(annotation) is Annotated:
        return choices_of(get_args(annotation)[0])
    if get_origin(annotation) is Literal:
        return get_args(annotation)
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return tuple(member.value for member in annotation)
    if isinstance(annotation, UnionType) or get_origin(annotation) is Union:
        each = [choices_of(member) for member in get_args(annotation)]
        return tuple(chain.from_iterable(each)) if all(each) else ()
    return ()


def one_of(choices: tuple[object, ...]) -> Reader:
    """The reader of a value that is one of ``choices``."""

    def read(value: object) -> object:
        if value not in choices:
            said = ", ".join(sorted(map(str, filter(None, choices))))
            raise ValueError(f"is one of {said}; got {value!r}")
        return value

    return read


def reader_of(annotation: Any) -> Reader | None:
    """How a parameter typed ``annotation`` reads what it is given: its
    ``Reads``, else the choices its type names, else as it comes (None)."""

    if get_origin(annotation) is Annotated:
        marked = [marker.read for marker in get_args(annotation)[1:] if isinstance(marker, Reads)]
        if marked:
            return marked[0]
    choices = choices_of(annotation)
    return one_of(choices) if choices else None


@functools.cache
def readers(function: Callable) -> Mapping[str, tuple[int | None, Reader]]:
    """Each parameter of ``function`` that reads what it is given: its
    position (None for one given only by name) and its reader. Read at first
    use, once every name its annotations use is defined."""

    hints = get_type_hints(function, include_extras=True)
    found = {}
    for index, parameter in enumerate(inspect.signature(function).parameters.values()):
        reader = reader_of(hints.get(parameter.name))
        if reader is None or parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            continue
        found[parameter.name] = (None if parameter.kind is parameter.KEYWORD_ONLY else index, reader)
    return found


def read(reader: Reader, value: Any, name: str) -> Any:
    """``value`` read by ``reader``, a refusal said as the template's error,
    after ``name``, what the template wrote it as."""

    try:
        return reader(value)
    except (ValueError, TemplateSyntaxError) as error:
        raise TemplateSyntaxError(f"{name} {error}") from None


def reading[F: Callable[..., Any]](function: F) -> F:
    """``function``, each argument a parameter reads (``readers``) read before
    it is called: the one place a filter's or a tag's argument is read."""

    @functools.wraps(function)
    def called(*args: Any, **kwargs: Any) -> Any:
        given = list(args)
        for name, (index, reader) in readers(function).items():
            if index is not None and index < len(given):
                given[index] = read(reader, given[index], f"{function.__name__} {name}=")
            elif name in kwargs:
                kwargs[name] = read(reader, kwargs[name], f"{function.__name__} {name}=")
        return function(*given, **kwargs)

    # What it wraps, called alike: its arguments read, its signature kept.
    return cast(F, called)


def literal(value: Any) -> tuple[bool, Any]:
    """``(True, the value)`` when ``value``, an expression or a variable of a
    compiled template, is written as a literal; else ``(False, None)``."""

    if isinstance(value, FilterExpression):
        if value.filters:
            return False, None
        value = value.var
    if not isinstance(value, Variable):
        return True, value
    if value.literal is not None:
        return True, value.literal
    lookups = value.lookups or ()
    if len(lookups) == 1 and lookups[0] in _WORDS:
        return True, _WORDS[lookups[0]]
    return False, None
