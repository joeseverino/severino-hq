"""What a stranger must not read, declared once, on the field that holds it.

``private(field, NAME)`` makes the attribute itself the stand-in while demo
data is shown, so a page, a table, a finding or a chart that reads the plain
field cannot show the real value, and has nothing to remember. The field is a
model's, or a declared shape's (``private(Field(default=""), NAME)``), whose
records pass ``as_shown`` where they are loaded.

The record holds the stored value throughout (``instance.__dict__``), and a
stand-in holds the value it stands for, so what reaches the database is always
the stored one: assigned to a private field, or sent to a query, a stand-in is
the value behind it (``stored``). Words made from one are not, so the database
refuses to write while stand-ins are shown (``sqlite.base``), and everything
that writes runs in ``demo_mode.stored_values``. A column selected raw
(``values_list``, ``Sum``) passes no attribute, so that is refused too while
stand-ins are shown (``sqlite.compiler``).
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from functools import cache, partial
from typing import Any, override

from django.db.models import Field, Model
from django.db.models.query_utils import DeferredAttribute
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from hq.platform.core.demo_mode import current_demo

from .demo import amount_for, identifier_for, name_for, sentence_for
from .money import quantize_money
from .quoted import Quoted


class StandIn:
    """A value shown in place of the stored one it ``stands_for``."""

    __slots__ = ()

    def __conform__(self, _protocol: object) -> str:
        """What sqlite3 binds where a stand-in is a statement's parameter."""

        return str(stored(self))


class _Text(StandIn, Quoted):
    @override
    def __reduce__(self) -> Any:
        # A kept answer holds what was shown, never what it stood for.
        return Quoted, (str(self),)


class _Amount(StandIn, Decimal):
    @override
    def __str__(self) -> str:
        said = _Text(super().__str__())
        vars(said).update(stands_for=str(stored(self)))
        return said


def stored(value: Any) -> Any:
    """The value ``value`` stands for, or itself."""

    return vars(value).get("stands_for", value) if isinstance(value, StandIn) else value


@dataclass(frozen=True, slots=True)
class Kind:
    """What a private field's stand-in is made as. Money ``scaled`` by another
    private amount of its record, or of one it belongs to (``account.balance``),
    keeps its proportion to it, so a history ends at the figure beside it."""

    name: str
    scaled: str = ""

    def stand_in(self, record: Any, real: Any, key: str) -> Any:
        shown: Any
        match self.name:
            case "amount":
                shown = _Amount(self._amount(record, quantize_money(Decimal(str(real))), key))
            case "sentence":
                shown = _Text(sentence_for(key))
            case "identifier":
                shown = _Text(identifier_for(str(real), key))
            case _:
                shown = _Text(name_for(key))
        shown.stands_for = real
        return shown

    def _amount(self, record: Any, real: Decimal, key: str) -> Decimal:
        if self.scaled:
            whole: Any = record
            for step in self.scaled.split("."):
                whole = getattr(whole, step)
            if whole and (of := Decimal(str(stored(whole)))):
                return quantize_money(real * whole / of)
        return amount_for(real, key)


AMOUNT = Kind("amount")
NAME = Kind("name")
# Someone's own words: a note, a purpose, a message.
SENTENCE = Kind("sentence")
# A number, an address or a code: its shape, in other letters and digits.
IDENTIFIER = Kind("identifier")


def scaled(by: str) -> Kind:
    """Money in proportion to the private amount at ``by``, on the record or on one it belongs to."""

    return Kind("amount", scaled=by)


class PrivateValue(DeferredAttribute):
    """A private field's attribute: its stand-in while a demo shows them, else what is stored."""

    @override
    def __get__(self, instance: Any, cls: Any = None) -> Any:
        if instance is None:
            return self
        held = instance.__dict__
        name = self.field.attname
        value = held[name] if name in held else super().__get__(instance, cls)
        demo = current_demo()
        # An empty field is a fact, and an expression not yet saved is no value.
        if demo is None or value == "" or not isinstance(value, str | Decimal | int | float | dict):
            return value
        demo.told = True
        if not demo.showing:
            return value
        return vars(self.field)["private_kind"].stand_in(
            instance, value, f"{instance._meta.label}/{instance.pk}/{name}"
        )

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__[self.field.attname] = stored(value)


def private[AnyField](field: AnyField, kind: Kind) -> AnyField:
    """``field``, whose value a demo shows as a stand-in of ``kind``."""

    # A model's field is asked for first: a start declares every model, and
    # must load no pydantic to do it.
    if isinstance(field, Field):
        # Every value on its way to a column, to be saved, checked or compared,
        # passes ``to_python``, which makes a plain one of a stand-in's amount.
        vars(field).update(
            private_kind=kind, descriptor_class=PrivateValue, to_python=partial(_to_python, field.to_python)
        )
    elif isinstance(field, FieldInfo):
        field.metadata.append(kind)
    else:
        raise TypeError(f"{field!r} is no field a value is kept in.")
    return field


def _to_python(read: Callable[[Any], Any], value: Any) -> Any:
    return read(stored(value))


@cache
def private_in(declared: type[Model | BaseModel]) -> dict[str, Kind]:
    """The private fields of ``declared``, by name, each with what stands in for
    it: not one of a kind of its own, whose value is made of other records' words."""

    if issubclass(declared, BaseModel):
        return {
            name: kind for name, field in declared.model_fields.items() for kind in field.metadata if type(kind) is Kind
        }
    fields = declared._meta.concrete_fields
    return {field.attname: kind for field in fields if type(kind := vars(field).get("private_kind")) is Kind}


def as_shown[Shape: BaseModel](records: tuple[Shape, ...]) -> tuple[Shape, ...]:
    """``records`` of one declared shape as this reader sees them."""

    if current_demo() is None or not records or not private_in(type(records[0])):
        return records
    return tuple(record.model_copy(update=stand_ins(type(record), vars(record))) for record in records)


def stand_ins(shape: type[BaseModel], held: Mapping[str, Any]) -> dict[str, Any]:
    """What this reader sees in place of the values ``held``, a record of
    ``shape``, keeps as private: nothing outside a demo. It is known by its
    ``id``, so it keeps its stand-ins from one reading to the next."""

    if (demo := current_demo()) is None:
        return {}
    demo.told = True
    if not demo.showing:
        return {}
    known = f"{shape.__name__}/{held['id']}"
    private = {name: (kind, real) for name, kind in private_in(shape).items() if (real := held.get(name))}
    return {name: kind.stand_in(held, real, f"{known}/{name}") for name, (kind, real) in private.items()}
