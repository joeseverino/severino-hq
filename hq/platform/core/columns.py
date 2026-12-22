"""A model's own column by its name, where ``_meta.get_field`` also answers a
relation another model declares, which has no value, length or key of its own."""

from typing import Any

from django.db.models import Field, Model


def column(model: Model | type[Model], name: str) -> Field[Any, Any]:
    """The column ``name`` of ``model``, ``pk`` its key's."""

    field = model._meta.pk if name == "pk" else model._meta.get_field(name)
    if not isinstance(field, Field):
        raise TypeError(f"{model._meta.label}.{name} is a relation another model declares, not a column.")
    return field


def longest(model: Model | type[Model], name: str) -> int:
    """How many characters the column ``name`` of ``model`` holds."""

    if (length := column(model, name).max_length) is None:
        raise TypeError(f"{model._meta.label}.{name} declares no max_length.")
    return length
