"""Readings: what a connection reports that HQ shows and never declares.

A reading is only observed (a host's firewall, a Worker), where a
resource kind in ``providers.PROVIDERS`` is something HQ can create, reconcile
or delete. Each source's readings are a module here, and only a module
``provider_adapters.ADMITTED`` reaches is registered; the rules every reading
keeps are docs/Derived-Facts.md#readings.

What reads the registry is here, above the readings modules, so neither they
nor their contract import what imports them.
"""

import copyreg
from collections.abc import Iterable
from functools import cache
from typing import Any

from pydantic import TypeAdapter

from .contract import ObservationRecord, ObservationSpec, ReadingPart, Stamp, registry

# The registry is gathered from the admitted modules, which import the readings
# modules here, so it is read from there only when first used.
lazy from ..provider_adapters import OBSERVATIONS
lazy from ..providers import record_type


def _registered(kind: str) -> ObservationSpec:
    """The admitted reading of ``kind``."""

    return OBSERVATIONS[kind]


# A spec is a declaration, not data. A stored value that refers to one keeps
# its kind, and loading it finds the admitted spec again. Registered here, which
# Python runs before any readings module, so no spec is ever stored by value.
copyreg.pickle(ObservationSpec, lambda spec: (_registered, (spec.kind,)))


def snapshot_records(snapshot: Any) -> tuple[ObservationRecord, ...]:
    """A stored snapshot's records as its kind's schema reads them, refusing
    one it does not admit; none for a kind nothing reads."""

    record = record_type(snapshot.kind)
    return () if record is None else _records(record).validate_python(snapshot.records)


def stored_record[R](kind: str, record: Any, shape: type[R]) -> R:
    """One record of ``kind`` as ``snapshot_records`` reads each of its snapshot's,
    for a reader that holds it as stored; ``shape`` is the type the reader
    takes, refused where the kind's schema is another."""

    declared = record_type(kind)
    if declared is None:
        raise TypeError(f"{kind!r} is no declared reading, so it has no record shape.")
    read = declared.model_validate(record)
    if not isinstance(read, shape):
        raise TypeError(f"{kind!r} is read as {type(read).__name__}, not {shape.__name__}.")
    return read


def admitted(kind: str, records: Iterable[Any]) -> tuple[tuple[ObservationRecord, ...], int]:
    """The records ``kind``'s schema admits, and how many it does not."""

    return (record_type(kind) or ObservationRecord).admit(records)


@cache
def _records(record: type[ObservationRecord]) -> TypeAdapter[Any]:
    # Built at runtime: a type held in a variable is no static type.
    shape: Any = tuple.__class_getitem__((record, ...))
    return TypeAdapter(shape)


def read_together(kinds: Iterable[str]) -> set[str]:
    """``kinds`` and every kind read in the same pass as one of them."""

    asked = set(kinds)
    roots = {(OBSERVATIONS[kind].read_with or kind) if kind in OBSERVATIONS else kind for kind in asked}
    return asked | {kind for kind, spec in OBSERVATIONS.items() if (spec.read_with or kind) in roots}


__all__ = [
    "OBSERVATIONS",
    "ObservationRecord",
    "ObservationSpec",
    "ReadingPart",
    "Stamp",
    "admitted",
    "read_together",
    "registry",
    "snapshot_records",
    "stored_record",
]
