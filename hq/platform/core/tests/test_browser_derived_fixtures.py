"""Every list page, filled with the longest values its model can hold.

The crowded estate is written by hand, so it holds only the values someone
thought of; a list nobody wrote rows for lays out on whatever the example
estate gives it. Here every view in the URLconf that draws its rows through
``ListPageMixin`` gets a page, and its model's rows are derived from the
model's own fields: text at its ``max_length`` in words that must wrap with an
identifier and a digest among them, a paragraph for free text, an address as
long as the field takes, a number at the largest its field and validators allow,
the longest label of every choice, and a JSON value as its declared shape
reads the field's default. One more row leaves every field that
may be empty empty, since a list can show only the rows where a field (a
removal time, say) is unset. Every row has a row of each model that points
back at it, since a list can show only the rows something hangs off. A new list
view is covered the day it is routed, and a new field the day it is declared.

Every row passes the model's own ``full_clean`` (its validators and its
``Meta.constraints``), so the rows are ones HQ could store. Every value is
invented: names are under example.com.
"""

from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime, time
from decimal import Decimal
from itertools import count, product

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from pydantic_core import to_jsonable_python

from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.references import ReferenceField
from hq.platform.application.resources import resource_registry
from hq.platform.application.routes import routed
from hq.platform.core import seeds
from hq.platform.core.stored_json import StoredJSONField

# Words a record really says, run to the field's length so a column must wrap them.
_WORDS = (
    "An example value written out to the full length its field allows so that every column it is shown in "
    "has to hold the longest one a record can carry and still keep inside the box it is drawn in"
)
_PARAGRAPH = (
    "An example note written the way an operator writes one: what was bought or done, why it was needed, "
    "what it replaced, and what to check the next time it comes up. It runs to several sentences, names an "
    "identifier such as {token} and a digest such as {digest} in passing, and keeps going long enough that "
    "a cell showing it must clamp or wrap it rather than widen its column to fit. A layout that holds this "
    "holds a real one."
)


def _token(index: int) -> str:
    """One unbroken run with no space in it, as long as an order number or a part number."""

    return f"example-{index:04d}-0123456789ab"


def _digest(index: int) -> str:
    """A run of letters and digits with no seam or hyphen in it, as long as a
    content digest or a subject an identity provider issues."""

    return f"{index:04x}{'0123456789abcdef' * 4}"[:64]


def _words(length: int, index: int) -> str:
    """Words to ``length``, the identifier and the digest among them, unique to the row."""

    words = _WORDS.split()
    said = " ".join((*words[:2], _token(index), _digest(index)))
    for word in words[2:] * 4:
        if len(said) + 1 + len(word) > length:
            break
        said += " " + word
    return said[:length]


def _url(length: int, index: int) -> str:
    said = f"https://an-example-site-with-a-long-name-{index}.example.com/"
    while len(said) < length:
        said += "an-example-page-with-a-long-path/"
    return said[:length].rstrip("/-")


# The largest amount one person's household records: a six-figure purchase.
LARGEST_AMOUNT = Decimal("999999.99")


def _largest(field: models.Field) -> int | Decimal:
    """The largest number the field stores and its validators admit; money no
    larger than LARGEST_AMOUNT."""

    limits = [validator.limit_value for validator in field.validators if isinstance(validator, MaxValueValidator)]
    if isinstance(field, models.DecimalField):
        whole = Decimal(10) ** (field.max_digits - field.decimal_places)
        limits += [whole - Decimal(1).scaleb(-field.decimal_places), LARGEST_AMOUNT]
    return min(limits)


def _longest_first(field: models.Field) -> list[str]:
    """The field's choices, the one with the longest label first."""

    return [value for value, label in sorted(field.flatchoices, key=lambda choice: -len(str(choice[1]))) if value != ""]


def _when() -> datetime:
    """A day whose date reads at its longest: two-digit, in the longest month."""

    today = timezone.localdate()
    return timezone.make_aware(datetime.combine(today.replace(year=today.year - 1, month=9, day=28), time(23, 59)))


def _value(field: models.Field, index: int):
    """The worst-case value for one field, or None to leave it at its default."""

    length = getattr(field, "max_length", None)
    if isinstance(field, models.URLField):
        return _url(length, index)
    if isinstance(field, models.EmailField):
        return f"an-example-address-with-a-long-name-{index}@example.com"
    if isinstance(field, models.SlugField):
        return slugify(_words(length, index))[:length].strip("-")
    if isinstance(field, models.FileField):
        name = f"example/{slugify(_words(length, index))}"
        return name[: length - len(".pdf")].rstrip("-") + ".pdf"
    if isinstance(field, models.CharField):
        return _words(length, index)
    if isinstance(field, models.TextField):
        return _PARAGRAPH.format(token=_token(index), digest=_digest(index))
    if isinstance(field, (models.DecimalField, models.IntegerField)):
        return _largest(field)
    if isinstance(field, models.DateTimeField):
        return _when()
    if isinstance(field, models.DateField):
        return _when().date()
    return None


def _smaller(number: int | Decimal) -> int | Decimal:
    """The largest run of nines a digit shorter: 32767 to 9999, 9999.99 to 999.99."""

    nines = 10 ** (len(str(int(number))) - 1) - 1
    return nines + (number - int(number)) if isinstance(number, Decimal) else nines


def _save_with_stopped_clocks(row):
    """Save the row with every moment its save would read off the clock (a
    `created_at`, an `updated_at`) set to the one `_when` gives: read off the
    clock, a list's dates and times are as long as the hour the run happens
    to reach it, and so are the widths its columns are drawn at.

    A moment that is only a default is given before the save, since a row
    may never be written twice (the audit log); one the save stamps itself
    (`auto_now`) is set after it."""

    clocks = {
        field: _when() if isinstance(field, models.DateTimeField) else _when().date()
        for field in row._meta.concrete_fields
        if isinstance(field, models.DateField) and not _filled(field)
    }
    for field, value in clocks.items():
        setattr(row, field.attname, value)
    row.save()
    stamped = {field.name: value for field, value in clocks.items() if field.auto_now or field.auto_now_add}
    if stamped:
        type(row)._base_manager.filter(pk=row.pk).update(**stamped)


def _admitted(model, values, exclude):
    """``values`` with each number its model's rules refuse made a digit shorter
    until they admit it: a rule can bound a number its field does not. Text a
    rule refuses has a format no length can stand in for (a VIN), so a field
    that may be blank is left blank."""

    while True:
        try:
            model(**values).full_clean(exclude=exclude, validate_unique=False)
        except ValidationError as error:
            refused = {
                name: _smaller(values[name])
                for name in error.message_dict
                if isinstance(values.get(name), (int, Decimal)) and values[name] > 9
            } | {
                name: ""
                for name in error.message_dict
                if isinstance(values.get(name), str) and values[name] and model._meta.get_field(name).blank
            }
            if not refused:
                raise
            values |= refused
        else:
            return values


def _filled(field: models.Field) -> bool:
    """Whether a row's value for ``field`` is derived here. Keys HQ assigns,
    relations and what HQ computes are not; a reference names a record, so it
    is left empty. A key the row names itself (a commit) is text like any other."""

    return (
        field.concrete
        and field.editable
        and not (field.primary_key and (field.has_default() or isinstance(field, models.AutoField)))
        and not field.is_relation
        and not isinstance(field, ReferenceField)
        and not isinstance(field, (models.BooleanField, models.JSONField))
    )


def _shaped(model, values):
    """Each JSON value that must hold something, as its declared shape reads
    the field's default and HQ writes it: a shape's every field, at its default."""

    row = model(**values)
    return {
        field.name: to_jsonable_python(field.load(row))
        for field in model._meta.concrete_fields
        if isinstance(field, StoredJSONField) and not field.blank and field.name not in values
    }


def _required(field: models.Field) -> bool:
    """Whether ``field`` is a relation a row cannot be stored without."""

    return field.is_relation and field.concrete and field.editable and not field.null and not field.primary_key


def _pointing_back(model: type[models.Model]):
    """Each one-to-many relation another model points at ``model`` through."""

    return [relation for relation in model._meta.related_objects if relation.one_to_many and not relation.hidden]


def _many(model: type[models.Model]) -> bool:
    """Whether ``model`` holds more than one row: a key that is set for it, never written, holds one."""

    key = model._meta.pk
    return key.editable or not key.has_default()


class _Fill:
    """Rows for each model a list shows, one for each model they relate to, and
    one of each model pointing back at every row."""

    def __init__(self, user):
        self.user = user
        self.rows: dict[type[models.Model], list[models.Model]] = {}
        self.index: defaultdict[type[models.Model], count] = defaultdict(count)
        # Models whose rows are being written, so a required relation that
        # leads back to one is a cycle no row can be stored in.
        self.building: set[type[models.Model]] = set()
        # Rows still owed their children, each with the models above it.
        self.waiting: list[tuple[models.Model, frozenset[type[models.Model]]]] = []

    def rows_for(self, model: type[models.Model]) -> list[models.Model]:
        """Enough rows that every choice of every field is shown at least once,
        and one more with every field that may be empty left empty."""

        if model not in self.rows:
            if model in self.building:
                raise AssertionError(f"{model.__name__} needs a row of its own to be stored")
            self.building.add(model)
            choices = [_longest_first(field) for field in model._meta.concrete_fields if field.choices]
            held = max([3, *(len(each) for each in choices)]) if _many(model) else 1
            full = [self._row(model) for _ in range(held)]
            self.rows[model] = [*full, self._row(model, sparse=True)] if _many(model) else full
            self.building.discard(model)
            for row in full:
                self._relate(row)
            self.waiting += [(row, frozenset({model})) for row in self.rows[model]]
            if not self.building:
                self._fill_children()
        return self.rows[model]

    def _fill_children(self):
        """A row of each model pointing back at every waiting row, and so on
        down, never to a model already above it."""

        while self.waiting:
            parent, above = self.waiting.pop()
            for relation in _pointing_back(type(parent)):
                # A row pointing at two parents (a pair one constraint keeps
                # unique) was written for whichever parent was filled first.
                if (
                    relation.related_model in above
                    or relation.related_model._base_manager.filter(**{relation.field.name: parent}).exists()
                ):
                    continue
                child = self._row(relation.related_model, {relation.field.name: parent})
                self._relate(child)
                self.waiting.append((child, above | {relation.related_model}))

    def _row(self, model, given=None, *, sparse=False):
        """A row of ``model`` holding ``given``, each required relation pointed
        at a row of its own; a sparse one leaves every field that may be empty."""

        index = next(self.index[model])
        given = given or {}
        given |= {
            field.name: self._target(field.related_model)
            for field in model._meta.concrete_fields
            if _required(field) and field.name not in given
        }
        if not sparse:
            # The user is there before any row, so a row points at them as it
            # is written: some rows (the audit log) are never written twice.
            given |= {
                field.name: self.user
                for field in model._meta.concrete_fields
                if field.is_relation and field.null and field.related_model is get_user_model()
                if field.name not in given
            }
        fields = [field for field in model._meta.concrete_fields if _filled(field) and not (sparse and field.null)]
        chosen = [field for field in fields if field.choices]
        plain = given | {
            field.name: value for field in fields if not field.choices if (value := _value(field, index)) is not None
        }
        plain = _admitted(model, plain | _shaped(model, plain), exclude=[field.name for field in chosen])
        # Row `index` starts each choice field `index` places down its longest-first list.
        ranked = []
        for field in chosen:
            values = _longest_first(field)
            ranked.append(values[index % len(values) :] + values[: index % len(values)])
        last = None
        for combination in product(*ranked):
            row = model(**plain, **{field.name: value for field, value in zip(chosen, combination, strict=True)})
            try:
                row.full_clean()
            except ValidationError as error:
                last = error
                continue
            _save_with_stopped_clocks(row)
            return row
        raise AssertionError(f"no {model.__name__} row its own rules admit: {last}")

    def _relate(self, row):
        """Each optional relation still empty pointed at a row of its own."""

        empty = [
            field
            for field in row._meta.concrete_fields
            if field.is_relation and field.null and getattr(row, field.attname) is None
        ]
        for field in empty:
            setattr(row, field.name, self._target(field.related_model))
        if empty:
            row.full_clean()
            _save_with_stopped_clocks(row)
        for field in row._meta.many_to_many:
            getattr(row, field.name).add(self._target(field.related_model))

    def _target(self, model):
        if model is get_user_model():
            return self.user
        return self.rows_for(model)[0]


def list_views():
    """Every routed list page's model, the one its list read searches or the
    one it names, by URL name. An extension's list is its own to fill; every
    host list names its model."""

    found = {}
    for route in routed():
        view = route.view
        if not (isinstance(view, type) and issubclass(view, ListPageMixin)):
            continue
        search = resource_registry()[view.resource].search
        model = search.model if search else getattr(view, "model", None)
        if model is None:
            if view.__module__.startswith("hq."):
                raise AssertionError(f"{route.name} names no model, so no row can be derived for it")
            continue
        if route.pattern.pattern.regex.groups:
            raise AssertionError(f"{route.name} takes arguments a derived page cannot fill")
        found[route.name] = model
    return found


def build_derived_estate(user):
    """Rows for every list, owned by ``user``."""

    fill = _Fill(user)
    for model in list_views().values():
        fill.rows_for(model)


seeds.register("derived", seeds.Seed(build_derived_estate))


def derived_pages():
    """One page per list, named under derived/ so a failure says which estate."""

    return {f"derived/{name.replace(':', '/')}": (lambda name=name: reverse(name), ExitStack) for name in list_views()}
