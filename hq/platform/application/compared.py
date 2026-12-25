"""What a ``compared`` derivation's answer may be, so a reader can be keyed on
it (``derivations.derivation``)."""

import inspect
from annotationlib import Format
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any

# What a compared answer may hold: values whose ``repr`` is the same in every
# process for equal values, unlike a set's, a dict's order or an object's address.
_PLAIN = (type(None), bool, int, float, str, bytes, datetime, date, timedelta, Enum)


def comparable(value: Any) -> bool:
    if isinstance(value, _PLAIN):
        return True
    if isinstance(value, tuple):
        return all(comparable(each) for each in value)
    if is_dataclass(value) and not isinstance(value, type) and value.__dataclass_params__.frozen:  # type: ignore[attr-defined]  # every dataclass carries its parameters
        return all(comparable(getattr(value, each.name)) for each in fields(value))
    return False


def asked_bare(function: Callable[..., Any]) -> bool:
    """Whether ``function`` answers with no arguments, as a key asks it."""

    try:
        # Its annotations as written: evaluated, one would load what it names.
        inspect.signature(function, annotation_format=Format.STRING).bind()
    except TypeError:
        return False
    return True
