"""The estate's controller's sweeps, each reported as the machine it runs on."""

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any

from django.db.models import Q
from django.utils import timezone

from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import inventory_testing, reading_due, sweep_verdict
from hq.platform.application.cadence import slowest_sweep_interval
from hq.platform.application.read_requests import ASKED_OF

from .names import CONTROLLER

store = partial(inventory_testing.store, controller_id=CONTROLLER)

Change = Mapping[str, Any] | Callable[[dict], dict | None]


def amend(kind: str, /, *added: dict, change: Change | None = None, **match: Any) -> list[dict]:
    """The reading of ``kind`` the estate holds, as a later sweep read it:
    each record whose fields hold ``match`` changed by ``change`` (its fields
    laid over the record, or what the function makes of it, None leaving it
    out), then ``added``; returned as stored, read when it was."""

    def changed(record: dict) -> dict | None:
        if change is None or any(record.get(field) != value for field, value in match.items()):
            return record
        return {**record, **change} if isinstance(change, Mapping) else change(record)

    held = ProviderInventory.objects.get(kind=kind)
    stored: list[Any] = held.records
    amended = [*(each for each in map(changed, stored) if each is not None), *added]
    held.records = amended
    held.save(update_fields=["records"])
    return amended


def read_again(**which: Any) -> None:
    """Each reading the estate holds, or those ``which`` picks out, read again now as it stands."""

    now = timezone.now()
    ProviderInventory.objects.filter(**which).update(observed_at=now, read_at=now)
    if ProviderInventory.objects.filter(kind=REPOSITORY_KIND).filter(**which).exists():
        # A repository's record names its own read, which its events are told since.
        amend(REPOSITORY_KIND, change={"read_at": now.isoformat()})
    read = ProviderInventory.objects.filter(**which).values_list("kind", "records")
    sweep_verdict.rows_reported({kind: {"ok": True, "records": records} for kind, records in read}, now)


def answered() -> None:
    """Each read asked for so far, as a run asks as it ends, was made and found what the estate holds."""

    now = timezone.now()
    reading_due.forget(Q(kind=ASKED_OF))
    reading_due.settle(Q(asked_at__isnull=False), now, now + slowest_sweep_interval())


def containers_read() -> None:
    """The containers read again by the sweep an apply asks for as it ends."""

    read_again(kind__in=CONTAINER_CHANGED)
    answered()
