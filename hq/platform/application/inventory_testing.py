"""A stored sweep for tests that read what the controller reported."""

from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts


def store(kind: str, *records: Any, age: timedelta = timedelta(0), **fields: Any) -> None:
    """One kind as a connected, reachable sweep reported it ``age`` ago.

    ``fields`` override the stored snapshot's own: ``reachable``, ``error``,
    ``refused_parts`` (stored as a sweep stores them) and the rest.
    """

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


def whole_sweep(age: timedelta = timedelta(0)) -> None:
    """Every kind every sweep reads, as a pass that read them all left them
    ``age`` ago: a sweep is due again only with time or a request."""

    from hq.domains.control_plane.providers import STORED_KINDS
    from hq.platform.application.cadence import every_sweep

    for kind in STORED_KINDS:
        if every_sweep(kind):
            store(kind, age=age)
