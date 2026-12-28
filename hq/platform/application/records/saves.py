"""Saving a record held as its caller last read it, and the records it links to.

An asset, an expense, a writeup and a document are written the same way: the
domain's write permission, an audited create or update, the record held as last
read, its links found by the keys the command names them by, and ``full_clean``.
Each domain declares its ``save`` with ``linked_saver``, saying only what is its
own; any other write that changes a record the caller read holds it with ``held``.
"""

from annotationlib import Format, call_annotate_function
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from functools import cache
from types import NoneType, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    NotRequired,
    Required,
    TypeAliasType,
    TypedDict,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import ForeignKey, Model

from hq.platform.core.columns import column

from ..absence import Absent
from ..answer_fields import CallMessage
from ..command_fields import Names, names_of
from ..contracts import pascal
from ..describe import Describe
from ..domains import records_of
from ..json_schemas import Written, as_written
from ..labels import Listed
from ..record_errors import RecordNotFound, StaleRecord
from ..refusal_codes import Code
from ..section_declarations import load
from ..security import Principal
from .declaration import Records
lazy from ..plugins import composition
lazy from ..projection import answered, iso
lazy from ..resources import masked_kind, resource_registry
lazy from ..ui import ended

Save = Callable[..., dict[str, Any]]

# What a save says of the record it wrote, for every kind of record alike.
type Created = Annotated[bool, Describe("Whether the call created the record, rather than changing one HQ held.")]


@cache
def saved_type(resource: str) -> Any:
    """What a save of ``resource`` answers: the record as a read of one
    answers it, under the domain's noun, and whether the call created it.

    Read off the resource's declared record type, so a domain declares the
    shape of its record once and its save answers in it.
    """

    records = records_of(resource)
    spec = resource_registry()[resource]
    record = masked_kind(spec, listed=False) or masked_kind(spec, listed=True)
    saved: Any = TypedDict(  # type: ignore[misc]  # built per registered resource
        _saved_name(records),
        {"ok": Literal[True], "created": Created, records.noun: record, "message": CallMessage},
    )
    saved.__doc__ = f"The {records.title or records.noun} as saved, and whether the call created it."
    saved.__module__ = __name__
    return saved


def _saved_name(records: Records) -> str:
    return pascal(records.noun) + "Saved"


# What the call running now acts on, and its ``updated_at`` as the caller last read it.
_read: ContextVar[tuple[Any, str | None]] = ContextVar("read", default=(None, None))


@contextmanager
def read_at(record: Any, updated_at: str | None) -> Iterator[None]:
    """Hold ``record`` to the stale-write token a call of it sent, for as long
    as the call runs: refused here where it already changed, and again as
    ``held`` locks it. With no token it is taken as it is now."""

    with _read.set((record, updated_at)):
        _refuse_changed(record, record)
        yield


def _refuse_changed(record: Any, now: Any) -> None:
    read, updated_at = _read.get()
    # A record that keeps no ``updated_at`` has nothing to compare.
    if (
        updated_at
        and record is read
        and (moved := getattr(now, "updated_at", None))
        and moved.isoformat() != updated_at
    ):
        raise StaleRecord("That record changed after it was read.")


def held[Row: Model](record: Row) -> Row:
    """``record``, locked for this transaction, as the caller of the run last read it (``read_at``)."""

    try:
        locked = type(record)._default_manager.select_for_update().get(pk=record.pk)
    except ObjectDoesNotExist as exc:
        raise RecordNotFound("That record was not found.") from exc
    _refuse_changed(record, locked)
    return locked


def _absent(names: Names) -> bool:
    return names.resource in composition().absent


def _key(names: Names) -> str:
    return names.key or resource_registry()[names.resource].identifier or "pk"


def as_sent(record: Model, command: type) -> dict[str, Any]:
    """``record``'s value for each field of ``command``, as a caller sends it:
    a field that names other records (``Names``) holds each one's key, in the
    keys' own order, as a read of the record lists them. One that names
    records of a section that is off is left out, as its command leaves it."""

    values: dict[str, Any] = {}
    for name, names, _read in _row_fields(command):
        if names is not None and _absent(names):
            continue
        field = column(record, name)
        if names is None:
            values[name] = field.value_from_object(record)
            continue
        key = _key(names)
        linked = getattr(record, name)
        if field.many_to_many:
            values[name] = tuple(sorted(getattr(each, key) for each in linked.all()))
        else:
            values[name] = None if linked is None else getattr(linked, key)
    return values


@dataclass(frozen=True, slots=True)
class Later:
    """A field's value for ``row``, derived only when the answer keeps the field."""

    derive: Callable[[], Any]


def row[Shape](record: object, shape: type[Shape], **given: Any) -> Shape:
    """``record``, a model or any object, read as ``shape``, the TypedDict that
    declares the answer, each field as its type says.

    A field the record does not hold under its name is ``given``, a costly one
    as ``Later``; a field the shape does not require is left out unless given,
    and a field the read in progress does not keep (``projection.answering``)
    is neither read nor derived.
    """

    kept = answered(shape)
    values: dict[str, Any] = {}
    # A TypedDict, which a type variable cannot be bound to.
    declared: Any = shape
    for name, names, read in _row_fields(declared):
        if kept is not None and name not in kept:
            continue
        if name in given:
            value = given[name]
            values[name] = read(value.derive() if isinstance(value, Later) else value)
        elif name not in declared.__required_keys__:
            continue
        elif names is None:
            values[name] = read(getattr(record, name))
        else:
            values[name] = _linked(record, name, names)
    return cast("Shape", values)


def _linked(record: Any, name: str, names: Names) -> Any:
    if _absent(names):
        return None
    field = column(record, name)
    key = _key(names)
    if isinstance(field, ForeignKey) and key == field.target_field.name:
        return getattr(record, field.attname)
    linked = getattr(record, name)
    # Only a doc says whether it may be shared.
    shared = linked is not None and getattr(linked, "is_safe_for_ai_export", True)
    return getattr(linked, key) if shared else None


@cache
def _row_fields(shape: type) -> tuple[tuple[str, Names | None, Callable[[Any], Any]], ...]:
    hints = get_type_hints(shape, include_extras=True)
    return tuple((name, names_of(hint), _reader(hint)) for name, hint in hints.items())


def _reader(hint: Any) -> Callable[[Any], Any]:
    """How a field of type ``hint`` is read from the value its record holds;
    a part already held as a mapping, as a JSON field holds one, is kept."""

    if isinstance(hint, TypeAliasType):
        return _reader(hint.__value__)
    origin, args = get_origin(hint), get_args(hint)
    if origin is Annotated and any(isinstance(mark, Written) for mark in args[1:]):
        return lambda value: value if isinstance(value, Mapping) else as_written(value)
    if origin is Annotated:
        return _reader(args[0])
    if origin in (NotRequired, Required):
        return _reader(args[0])
    if origin is UnionType and NoneType in args and len(args) == 2:
        read = _reader(next(arg for arg in args if arg is not NoneType))
        return lambda value: None if value is None or value == "" else read(value)
    if origin is UnionType and list[str] in args:
        # A line that is a run (``Listed``), as its parts.
        return lambda value: list(map(str, value)) if isinstance(value, Listed) else _plain(value)
    if origin is list:
        each = _reader(args[0])
        return lambda value: [each(item) for item in value]
    if is_typeddict(hint):
        return lambda value: value if isinstance(value, Mapping) else row(value, hint)
    return _plain


def _plain(value: Any) -> Any:
    # An answer is JSON, so an absence or a run a view model holds is said in its words.
    if isinstance(value, Absent | Listed | Decimal | UUID):
        return str(value)
    if isinstance(value, date):
        return iso(value)
    return value


def written(command: Any, sent: frozenset[str] | None) -> dict[str, Any]:
    """The values a write sets on its record: the fields its caller ``sent``,
    or every field when ``sent`` is None (a create, or a caller that built the
    whole command). A field left out keeps what the record holds, since the
    command holds only its default there.
    """

    values = asdict(command)
    return values if sent is None else {name: value for name, value in values.items() if name in sent}


def linked_saver(resource: str, serialize: Callable[[Any], Mapping[str, Any]]) -> Save:
    """The create-or-update service of ``resource``, in the host call contract.

    An update writes only the fields its caller ``sent`` (``written``) and
    keeps the rest (``CapabilitySpec.keeps``). The answer holds the record,
    serialized, under the domain's noun.
    """

    records = records_of(resource)

    def save(
        command: Any,
        *,
        principal: Principal,
        sent: frozenset[str] | None = None,
        current: Model | None = None,
    ) -> dict[str, Any]:
        with transaction.atomic():
            record = load(records.model)() if current is None else held(current)
            record = saved(record, type(command), written(command, None if current is None else sent))
            done = "created" if current is None else "updated"
            return {
                "ok": True,
                "created": current is None,
                records.noun: serialize(record),
                "message": ended(f"{records.called} “{record}” {done}"),
            }

    save.__name__ = save.__qualname__ = f"save_{records.noun}"
    declared = save.__annotate__

    def annotate(wanted: Format) -> dict[str, Any]:
        # Its answer is named for the record type the registry holds, read
        # only once a value is asked for: a spec is validated by the names alone.
        annotations = dict(call_annotate_function(declared, wanted)) if declared else {}
        annotations["return"] = _saved_name(records) if wanted == Format.STRING else saved_type(resource)
        return annotations

    save.__annotate__ = annotate
    return save


def saved[Row: Model](record: Row, command: type, values: dict[str, Any], *, checked: Collection[str] = ()) -> Row:
    """``record`` saved holding ``values`` of ``command`` (``written``): a field
    that names other records (``Names``) links to each one it names, or the
    write is refused. ``checked`` are the fields the caller already validated."""

    sets = {}
    for name, names, _read in _row_fields(command):
        if name not in values:
            continue
        field = column(record, name)
        if names is not None and _absent(names):
            # What it is linked to there stays, and nothing new is linked to what is not here.
            if values[name]:
                raise ValidationError({name: ValidationError("HQ has no such records here.", code=Code.NOT_FOUND)})
            continue
        value = values[name] if names is None else _named(field, names, values[name])
        if field.many_to_many:
            sets[name] = value
        else:
            setattr(record, name, value)
    record.full_clean(exclude=checked)
    record.save()
    for name, found in sets.items():
        getattr(record, name).set(found)
    return record


def _named(field: Any, names: Names, value: Any) -> Any:
    """The records ``value`` names, every one or a refusal; for a field that
    holds one, that one, or None when it names none."""

    many = field.many_to_many
    if not many and value in (None, ""):
        return None
    key, wanted = _key(names), set(value) if many else {value}
    found = list(field.related_model._default_manager.filter(**{f"{key}__in": wanted}))
    if wanted - {getattr(record, key) for record in found}:
        records = records_of(names.resource)
        missing = f"A related {records.title or records.noun} was not found."
        raise ValidationError({field.name: ValidationError(missing, code=Code.NOT_FOUND)})
    return found if many else found[0]
