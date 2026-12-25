"""A stored sweep for tests that read what the controller reported."""

from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.providers import record_type
from hq.domains.control_plane.reading_parts import clean_refused_parts


def store(kind: str, *records: Any, age: timedelta = timedelta(0), **fields: Any) -> None:
    """One kind as a connected, reachable sweep reported it ``age`` ago.

    ``fields`` override the stored snapshot's own: ``reachable``, ``error``,
    ``refused_parts`` (stored as a sweep stores them) and the rest. A record
    whose kind is read through a connection and that names none was read
    through no one of them. One the kind's schema refuses, or holding a member
    it does not name, is refused here: a sweep could never have stored it.
    """

    if (shape := record_type(kind)) is not None and "connection_ref" in shape.model_fields:
        records = tuple({"connection_ref": "", **record} for record in records)

    if records and shape is not None:
        held, refused = shape.clean(records)
        unnamed = {name for record in records for name in record} - shape.model_fields.keys()
        if refused or unnamed:
            raise ValueError(f"The store never holds this {kind} record: {sorted(unnamed) or records}.")
        records = tuple(held)
    if "refused_parts" in fields:
        fields["refused_parts"] = clean_refused_parts(kind, fields["refused_parts"])
    read_at = timezone.now() - age
    ProviderInventory.objects.update_or_create(
        kind=kind,
        defaults={
            "records": list(records),
            "reachable": True,
            "connected": True,
            "observed_at": read_at,
            "read_at": read_at,
            "controller_id": "example-controller",
            **fields,
        },
    )


def nothing_asked() -> None:
    """The row of every kind, as a first start leaves it: due, and asked for by nobody."""

    from hq.platform.application import reading_due
    from hq.platform.application.host_work import declare_readings

    reading_due.declare({})
    declare_readings()


def asked_kinds() -> list[str]:
    """Each kind a read of was asked for and is not in yet."""

    from hq.platform.application import reading_due

    return sorted({row.kind for row in reading_due.asked()})


def rows_swept(age: timedelta = timedelta(0), **ages: timedelta) -> None:
    """The row of every kind a sweep reads, and of each step, as a pass that
    read them all left them ``age`` ago, but for each of ``ages``, by its name
    with ``_`` for the dot, left as long ago as it says: a sweep is due again
    only with time or a request."""

    from hq.platform.application import sweep_verdict

    nothing_asked()
    now = timezone.now()
    sweep_verdict.settle_steps(now - age, (*sweep_verdict.SweepStep,))
    for kind in sweep_verdict.clocks():
        read_at = now - ages.get(kind.replace(".", "_"), age)
        sweep_verdict.rows_reported({kind: {"ok": True, "records": []}}, read_at)


def whole_sweep(age: timedelta = timedelta(0), **ages: timedelta) -> None:
    """Every kind every sweep reads, stored empty, and its row (``rows_swept``)."""

    from hq.domains.control_plane.providers import STORED_KINDS
    from hq.platform.application.cadence import every_sweep

    rows_swept(age, **ages)
    for kind in filter(every_sweep, STORED_KINDS):
        store(kind, age=ages.get(kind.replace(".", "_"), age))
