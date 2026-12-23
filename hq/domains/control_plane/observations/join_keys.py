"""The keys a record joins by, each declared as the type of the member that holds it.

A machine, a service, a domain or a container is found on a record only
through these types: ``facts`` indexes every kind by them, so a kind that
types its members joins, and one that types none joins nothing. A key that
takes work to say (names only while a host is enabled) is a property of the
record, its answer typed the same way.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, fields
from functools import cache, cached_property
from types import EllipsisType, NoneType
from typing import Annotated, Any, Literal, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel

from hq.platform.core.network import host_of

from ..names import normalized_hostname

# What a key names. A machine's name and a DNS name are different keys, so a
# record about one never joins the other, however alike they are spelled. An
# upstream is the host a record forwards to, a DNS name, a machine's name or an
# address alike, so it reaches a subject by any of the three and is none of the
# names the record answers.
JoinKey = Literal["hostnames", "machines", "addresses", "containers", "keys", "devices", "upstreams"]
JOIN_KEYS: tuple[JoinKey, ...] = get_args(JoinKey)


@dataclass(frozen=True, slots=True)
class Names:
    """What the member it is written on names, and whether the record is that
    thing ``itself`` rather than something it uses."""

    key: JoinKey
    itself: bool = False


Hostname = Annotated[str, Names("hostnames")]
MachineName = Annotated[str, Names("machines")]
Address = Annotated[str, Names("addresses")]
# A container by its name on the record's machine, so its record has one too.
ContainerName = Annotated[str, Names("containers")]
# The container the record is about. Its declared node is the record's only
# place, since its machine already runs the container.
ThisContainer = Annotated[str, Names("containers", itself=True)]
# A public key, which is the key of whatever holds its private half.
PublicKey = Annotated[str, Names("keys")]
# A tailnet device, by the id that outlives its name.
DeviceId = Annotated[str, Names("devices")]
Upstream = Annotated[str, Names("upstreams")]


def container_key(host: Any, name: Any) -> str:
    """How a container is named across readings: its machine as the provider
    names it, and its name there. Neither can hold a slash."""

    machine, container = str(host or "").strip().lower(), str(name or "").strip()
    return f"{machine}/{container}" if machine and container else ""


_SPELLINGS: Mapping[JoinKey, Callable[[Any], str]] = {
    "hostnames": normalized_hostname,
    "machines": normalized_hostname,
    "addresses": host_of,
    "upstreams": lambda value: normalized_hostname(host_of(value)),
}


def spelled(key: JoinKey, values: Iterable[Any]) -> tuple[str, ...]:
    """``values`` in the one spelling ``key`` is compared in, each once, blanks left out."""

    spelling = _SPELLINGS.get(key, str)
    return tuple(dict.fromkeys(found for value in values if value and (found := spelling(value))))


@dataclass(frozen=True)
class Keys:
    """The keys a record holds, each kind of them in the record's order."""

    hostnames: tuple[str, ...] = ()
    machines: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    containers: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()
    upstreams: tuple[str, ...] = ()

    def each(self) -> Iterable[tuple[JoinKey, tuple[str, ...]]]:
        """Each kind of key with the values held of it, none among them."""

        return zip(JOIN_KEYS, vars(self).values(), strict=True)

    def __iter__(self) -> Iterator[tuple[JoinKey, str]]:
        for key, values in self.each():
            for value in values:
                yield key, value

    def __bool__(self) -> bool:
        return any(vars(self).values())


if tuple(field.name for field in fields(Keys)) != JOIN_KEYS:
    raise TypeError("Keys holds one member for each join key, in their order.")


type _Found = Iterator[tuple[Names, str]]


@dataclass(frozen=True)
class _Reader:
    """How the keys within one value are read, and what they name."""

    marks: frozenset[Names]
    read: Callable[[Any], _Found]


class _Shape:
    """A record class's members that hold keys."""

    def __init__(self, shape: type[BaseModel]):
        self._shape = shape

    @cached_property
    def readers(self) -> tuple[tuple[str, _Reader], ...]:
        return tuple((name, reader) for name, hint in self._members() if (reader := _reader(hint)) is not None)

    def _members(self) -> Iterator[tuple[str, Any]]:
        for name, field in self._shape.model_fields.items():
            yield name, Annotated[(field.annotation, *field.metadata)] if field.metadata else field.annotation
        for owner in self._shape.__mro__:
            if owner is BaseModel:
                return
            for name, member in vars(owner).items():
                read = member.fget if isinstance(member, property) else getattr(member, "func", None)
                if read is not None:
                    yield name, get_type_hints(read, include_extras=True).get("return")

    @cached_property
    def marks(self) -> frozenset[Names]:
        return frozenset(mark for _name, reader in self.readers for mark in reader.marks)

    def read(self, record: BaseModel) -> _Found:
        for name, reader in self.readers:
            yield from reader.read(getattr(record, name))


_shape = cache(_Shape)


def _reader(hint: Any) -> _Reader | None:
    """How the keys within a value of type ``hint`` are read, or None where it types none."""

    origin, inner = get_origin(hint), get_args(hint)
    if origin is Annotated:
        mark = next((meta for meta in inner[1:] if isinstance(meta, Names)), None)
        if mark is None:
            return _reader(inner[0])
        return _Reader(frozenset({mark}), lambda value: iter(((mark, value),)))
    if isinstance(hint, type) and issubclass(hint, BaseModel):
        shape = _shape(hint)
        return _Reader(shape.marks, shape.read) if shape.marks else None
    if origin is None:
        return None
    # A mapping's values, a sequence's items, or what an optional one is when it is there.
    held = [
        _reader(arg) for arg in (inner[-1:] if origin is dict else inner) if arg not in (NoneType, EllipsisType, ...)
    ]
    found = [reader for reader in held if reader is not None]
    if not found:
        return None
    if len(held) > 1:
        raise TypeError(f"{hint!r} holds a key in one of several types, so nothing says which it is.")
    of = found[0]
    if origin is Union:
        return _Reader(of.marks, lambda value: iter(()) if value is None else of.read(value))
    if origin is dict:
        return _Reader(of.marks, lambda value: (key for item in value.values() for key in of.read(item)))
    return _Reader(of.marks, lambda value: (key for item in value for key in of.read(item)))


@cache
def joins_by(shape: type[BaseModel] | None) -> frozenset[JoinKey]:
    """What a record of ``shape`` can name, and so what it could join."""

    return frozenset(mark.key for mark in _shape(shape).marks) if shape is not None else frozenset()


@cache
def is_container(shape: type[BaseModel]) -> bool:
    """Whether a record of ``shape`` is the container it names (``ThisContainer``)."""

    return any(mark.itself for mark in _shape(shape).marks)


def keys_of(record: BaseModel) -> Keys:
    """The keys ``record`` holds, each container keyed on the record's machine."""

    found: dict[JoinKey, list[str]] = {}
    for mark, value in _shape(type(record)).read(record):
        found.setdefault(mark.key, []).append(value)
    if "containers" in found:
        machine = next(iter(found.get("machines", ())), "")
        found["containers"] = [container_key(machine, name) for name in found["containers"]]
    return Keys(**{key: spelled(key, values) for key, values in found.items()})
