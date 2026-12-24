"""What a table's column holds, read from what it declares, its classes or the model field it sorts by."""

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Model

# What a column holds, which says how its cells set: prose wraps at words, an
# identifier is one line cut at its end, a number and a status keep
# their line (a number right-aligned in tabular figures), and a control column
# holds a tick-box or a row's actions and is never sorted or dropped.
COLUMN_KINDS = ("prose", "identifier", "numeric", "status", "control")

# The kind a column's classes already say, so it is not declared twice.
_KIND_OF_CLASS = {"date-col": "status", "actions-col": "control", "row-actions": "control"}


def column_kind(kind: str, css: str, otherwise: str = "prose") -> str:
    """The column's kind: the one declared, else the one its classes say, else ``otherwise``."""

    if kind:
        if kind not in COLUMN_KINDS:
            raise ValueError(f"A column holds {', '.join(COLUMN_KINDS)}, never {kind!r}.")
        return kind
    return next((_KIND_OF_CLASS[name] for name in css.split() if name in _KIND_OF_CLASS), otherwise)


_STATUS_FIELDS = (models.BooleanField, models.DateField, models.TimeField, models.DurationField)
_NUMERIC_FIELDS = (models.IntegerField, models.FloatField, models.DecimalField)


def field_kind(model: type[Model] | None, path: str) -> str:
    """The kind of what a model field holds, followed along ``a__b``: a choice,
    a flag or a time is a status, a number is numeric, anything else (or a
    name no field answers to, such as an annotation) is prose. A field the
    database derives holds what its output field does."""

    field = None
    for name in path.split("__") if path else ():
        if model is None:
            return "prose"
        try:
            field = model._meta.get_field(name)
        except FieldDoesNotExist:
            return "prose"
        model = field.related_model
    if isinstance(field, models.GeneratedField):
        field = field.output_field
    if not isinstance(field, models.Field) or field.is_relation:
        return "prose"
    if field.choices or isinstance(field, _STATUS_FIELDS):
        return "status"
    return "numeric" if isinstance(field, _NUMERIC_FIELDS) else "prose"


def check_drop(drop: int, css: str, label: str) -> None:
    """A drop rank is an order of leaving; a key column never leaves."""

    if drop < 0:
        raise ValueError(f"Column {label!r}: a drop rank is 1 or more, or 0 to keep it.")
    if drop and "key-col" in css.split():
        raise ValueError(f"Column {label!r} is kept at every width, so it has no drop rank.")
