"""Transport-neutral contracts for records projected into global search."""

from collections.abc import Iterator, Mapping
from dataclasses import KW_ONLY, dataclass
from functools import cache
from typing import TYPE_CHECKING, Any, Self
lazy from datetime import date

lazy from django.core.exceptions import FieldDoesNotExist, ValidationError
lazy from django.db import connection
lazy from django.db.models import Case, CharField, ExpressionWrapper, F, Func, TextField, Value, When
lazy from django.db.models.functions import NullIf, Replace

from hq.platform.core.columns import column

from .labels import field_label

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet
    from django.db.models.expressions import Expression

    from .security import Principal

# The index's columns: a record's title, what it is filed by, and its words.
COLUMNS = ("title", "identifiers", "body")


def search_lines(value: Any, labels: Mapping[str, str] = frozendict()) -> Iterator[str]:
    """One readable line per leaf of a field value, whatever shape it has.

    A body is read by the index and by a person: the snippet under a result
    is cut straight out of it. ``str()`` on a ``JSONField`` serves neither: it
    renders Python, and the punctuation carrying the meaning is what the
    tokenizer discards, so a key and its value would index as unrelated words.
    Each key is said as its field is labeled (``labels`` the titles a
    declaration gives them), and a list of plain values under one key is one
    line, so a snippet reads as the record's own page does.
    """

    if isinstance(value, dict):
        for key, item in value.items():
            label = field_label(str(key), labels.get(key))
            leaves = list(search_lines(item))
            if _plain(item) and leaves:
                yield f"{label}: {', '.join(leaves)}"
                continue
            for line in leaves:
                yield f"{label}: {line}"
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from search_lines(item)
    elif isinstance(value, bool):
        # Ahead of the numeric branch, since `bool` is an `int`. Words rather
        # than `False`, because a snippet is read by a person and neither
        # spelling is more searchable than the other.
        yield "yes" if value else "no"
    elif value is None:
        return
    else:
        # Collapsed, so a field holding a policy document does not spend the
        # snippet window on escaped newlines.
        text = " ".join(str(value).split())
        if text:
            yield text


def _plain(value: Any) -> bool:
    """Whether ``value`` is a list of values with no keys of their own."""

    return isinstance(value, (list, tuple, set, frozenset)) and not any(
        isinstance(item, (dict, list, tuple, set, frozenset)) for item in value
    )


def looked_up(instance: Model, lookup: str) -> Any:
    """The value a lookup such as ``item__institution__name`` reaches from
    ``instance``, each step a field of its model, a choice in its words;
    None past an empty relation."""

    value: Any = instance
    for name in lookup.split("__"):
        if value is None:
            return None
        field = value._meta.get_field(name)
        value = getattr(value, f"get_{field.name}_display")() if field.choices else getattr(value, field.name)
    return value


def said(column: str, words: Mapping[str, str] = frozendict()) -> Expression:
    """A text column as SQL reads it, each value ``words`` names in its words."""

    stored = ExpressionWrapper(F(column), output_field=CharField())
    if not words:
        return stored
    return Case(
        *(When(**{column: value}, then=Value(word)) for value, word in words.items()),
        default=stored,
        output_field=CharField(),
    )


def lines(*parts: Expression) -> Expression:
    """Each of ``parts`` that says something, a line of its own, as ``search_lines`` says it."""

    if not parts:
        return Value("", output_field=CharField())
    one_line = (Replace(Replace(part, Value("\r"), Value("")), Value("\n"), Value(" ")) for part in parts)
    return Func(
        Value("\n"),
        *(NullIf(part, Value("")) for part in one_line),
        function="concat_ws",
        output_field=CharField(),
    )


@dataclass(frozen=True, slots=True)
class SearchDefinition:
    """What a record is found by, in the index's three columns: its title, its
    identifiers, and its words (``fields``), the one column a result's snippet
    is cut from, so a slug, a path or an account's digits are found and never
    shown as the passage it matched.

    A record named by its own text columns is indexed where it lies
    (``in_place``): the index reads its row, and holds no copy of its text."""

    scope: str
    model: type[Model]
    identifier_field: str
    fields: tuple[str, ...]
    _: KW_ONLY
    label: str = ""
    title_field: str = ""
    badge_field: str = ""
    # The moment of the thing itself a result shows (an expense's date), never
    # the row's own save time; blank for a thing with none.
    timestamp_field: str = ""
    identifiers: tuple[str, ...] = ()

    @classmethod
    def of(cls, model: type[Model], identifier_field: str, fields: tuple[str, ...], **options: Any) -> Self:
        """A resource's search, whose scope and label its ``ResourceSpec``
        supplies from its own name and label."""

        return cls("", model, identifier_field, fields, **options)

    def object_id(self, instance: Model) -> str:
        return str(getattr(instance, self.identifier_field))

    def words(self) -> Mapping[str, Expression] | None:
        """Each of ``COLUMNS`` as SQL reads it from the record's row, or None
        where they are Python's to draw (``columns``): one that words them
        itself, names a relation or a value that is no text, or is keyed by
        something other than the row's own number."""

        drawn = type(self)
        if any(getattr(drawn, name) is not getattr(SearchDefinition, name) for name in ("title", "body", "columns")):
            return None
        named = {name: _text(self.model, name) for name in (self.title_field, *self.identifiers, *self.fields)}
        read = {name: text for name, text in named.items() if text is not None}
        if read.keys() != named.keys():
            return None
        filed, words = (lines(*(read[name] for name in names)) for names in (self.identifiers, self.fields))
        return dict(zip(COLUMNS, (read[self.title_field], filed, words), strict=True))

    @property
    def in_place(self) -> bool:
        """Whether the index reads this record's own row (``search_index.in_place``)."""

        return _in_place(self)

    # Each name is a lookup on the model, so a name that is no field (a property) fails here.
    def body(self, instance: Model) -> str:
        return _lines(instance, self.fields)

    def columns(self, instance: Model) -> dict[str, str]:
        """The index's row for ``instance``, by its column names."""

        return {
            "title": self.title(instance),
            "identifiers": _lines(instance, self.identifiers),
            "body": self.body(instance),
        }

    def title(self, instance: Model) -> str:
        return str(getattr(instance, self.title_field)) if self.title_field else str(instance)

    def badge(self, instance: Model) -> str:
        return str(getattr(instance, self.badge_field)) if self.badge_field else ""

    def timestamp(self, instance: Model) -> date | None:
        return getattr(instance, self.timestamp_field) if self.timestamp_field else None

    def listed(self, instance: Model) -> bool:
        """Whether a match on ``instance`` is a result: a row kept only as
        history is none."""

        return True

    def untold(self, principal: Principal) -> QuerySet | None:
        """The records ``principal`` may not be told of, left out of the match
        itself, so no count or place in the results says one was found; None
        for a kind that tells every reader the same."""

        return None

    def url(self, instance: Model) -> str:
        # Django leaves get_absolute_url for a model to define or not.
        return instance.get_absolute_url() if hasattr(instance, "get_absolute_url") else ""

    def records(self, object_ids: list[str]) -> dict[str, Model]:
        """Each record filed under one of ``object_ids``, by it, read in the
        identifier field's own type; one no longer there is left out."""

        model_field = column(self.model, self.identifier_field)
        typed_ids = [model_field.to_python(object_id) for object_id in object_ids]
        found = (
            self.model._default_manager.in_bulk(typed_ids)
            if self.identifier_field == "pk"
            else self.model._default_manager.in_bulk(typed_ids, field_name=self.identifier_field)
        )
        return {
            object_id: found[typed_id]
            for object_id, typed_id in zip(object_ids, typed_ids, strict=True)
            if typed_id in found
        }

    def page(self, object_id: str) -> str:
        """The page of the record filed under ``object_id``, or "" for one
        with none, or no longer there; a value its identifier cannot hold
        names none."""

        try:
            record = self.records([object_id]).get(object_id)
        except ValidationError:
            return ""
        return self.url(record) if record is not None else ""


def _text(model: type[Model], name: str) -> Expression | None:
    """The text column ``name`` of ``model`` as SQL reads it, a choice in its words; None for anything else."""

    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist:
        return None
    if not isinstance(field, CharField | TextField):
        return None
    return said(name, {str(value): str(label) for value, label in field.flatchoices if value})


@cache
def _in_place(definition: SearchDefinition) -> bool:
    key = definition.model._meta.pk
    # SQLite's own row number, which alone names a row for good.
    return key.db_type(connection) == "integer" and definition.words() is not None


def _lines(instance: Model, lookups: tuple[str, ...]) -> str:
    return "\n".join(line for lookup in lookups for line in search_lines(looked_up(instance, lookup)))
