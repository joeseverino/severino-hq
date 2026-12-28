"""Where requests to HQ came from, remembered per source device.

The one reading HQ takes of real traffic rather than of an API: which device or
address reached HQ, how (the tailnet leg, the proxy that forwarded it), when it
last did, and how many requests in the current window (``core.Arrival``).
It is no part of what the estate is derived from, so a request moves no answer.
"""

import logging
import threading
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from hq.platform.core.models import Arrival
from hq.platform.core.write_bounds import Bound
lazy from hq.platform.core.network import client_ip

from .projection import projected
from .reach import NETWORKS, network_of
lazy from . import tailnet
lazy from .answers.machine import ArrivalPart
lazy from .request.channel import forwarding_of

logger = logging.getLogger(__name__)

# A record older than the window is dropped on write and ignored on read, and
# at most MAX_SOURCES are kept.
WINDOW = timedelta(days=7)
MAX_SOURCES = 64

ARRIVALS = Bound(
    "arrivals",
    f"one row for each of at most {MAX_SOURCES} sources, each written at most once an interval",
)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


@dataclass
class _Pending:
    # When this process last wrote the source, and requests counted since.
    written: float | None = None
    count: int = 0
    arrival: Arrival | None = None


_pending: dict[str, _Pending] = {}
_lock = threading.Lock()


def _every() -> int:
    return settings.SEVERINO_REQUEST_PATH_SECONDS


def note(request) -> None:
    """Count this request; on an unsafe one, write every source that is due.

    A page load (a safe request) is only counted in memory. The next unsafe one
    (a POST such as the dashboard's glance refresh) writes each source this
    process has not written within ``SEVERINO_REQUEST_PATH_SECONDS``, in one
    write, best effort: a request never fails because of a failed write.
    """

    every = _every()
    if every <= 0:
        return

    address = client_ip(request)
    if not address:
        return
    safe = request.method in SAFE_METHODS
    with _lock:
        entry = _pending.setdefault(address, _Pending())
        entry.count += 1
        known = entry.arrival is not None
        due = entry.written is None or monotonic() - entry.written >= every
        _trim()
    # How it arrived is read once, and again only when it is about to be written.
    if not known or (due and not safe):
        arrival = _arrival(request, address)
        with _lock:
            entry.arrival = arrival
    if safe:
        return
    try:
        written = _due(every)
        if written:
            _write(written)
    except Exception as exc:  # noqa: BLE001 - an arrival never fails a request
        logger.warning(
            "An arrival could not be recorded: %s",
            exc.__class__.__name__,
            extra={"event": "hq.arrival.unrecorded"},
        )


def _trim() -> None:
    if len(_pending) > MAX_SOURCES * 4:
        oldest = sorted(_pending, key=lambda key: _pending[key].written or 0.0)
        for stale in oldest[:MAX_SOURCES]:
            _pending.pop(stale, None)


def _due(every: int) -> list[tuple[Arrival, int]]:
    """Each counted source not written within ``every``, marked written now."""

    now = monotonic()
    due = []
    with _lock:
        for entry in _pending.values():
            if not entry.count or entry.arrival is None:
                continue
            if entry.written is not None and now - entry.written < every:
                continue
            due.append((entry.arrival, entry.count))
            entry.written, entry.count = now, 0
    return due


def forget() -> None:
    """Drop every count this process holds."""

    with _lock:
        _pending.clear()


def _write(due: list[tuple[Arrival, int]]) -> None:
    """Store each ``(arrival, count)`` over its source's row, and drop every
    row past the window or the newest ``MAX_SOURCES``."""

    now = timezone.now()
    # Under the write lock from the start, so no count another process adds is lost.
    with transaction.atomic():
        kept = Arrival.objects.in_bulk([fresh.source for fresh, _count in due])
        rows: dict[str, Arrival] = {}
        for fresh, count in due:
            last = rows.get(fresh.source) or kept.get(fresh.source)
            fresh.first_seen, fresh.last_seen = last.first_seen if last else now, now
            fresh.window_start, fresh.count = now, count
            if last is not None and last.window_start > now - WINDOW:
                fresh.window_start, fresh.count = last.window_start, last.count + count
            rows[fresh.source] = fresh
        Arrival.objects.bulk_create(
            rows.values(), update_conflicts=True, unique_fields=["source"], update_fields=_WRITTEN
        )
        newest = Arrival.objects.order_by("-last_seen").values("pk")[:MAX_SOURCES]
        Arrival.objects.filter(Q(last_seen__lte=now - WINDOW) | ~Q(pk__in=newest)).delete()


_WRITTEN = [field.name for field in Arrival._meta.concrete_fields if not field.primary_key]


def _arrival(request, address: str) -> Arrival:
    """What identifies the source and how it arrived; nothing else."""

    device = tailnet.device_at(address)
    forwarding = forwarding_of(request)
    return Arrival(
        source=device.key if device is not None else address,
        address=address,
        channel=forwarding.channel.id,
        carried=device.peer_path if device is not None else "",
        forwarded_by=forwarding.peer if forwarding.trusted else "",
    )


# ----- Reading it back -----------------------------------------------------------

_CARRIED = {
    "direct": "directly over the tailnet",
    "relayed": "relayed over the tailnet",
    "negotiating": "over the tailnet",
}
_CHANNELS = {
    "tailnet": "over the tailnet",
    "network": f"from the {NETWORKS['network'].lower()}",
    "here": "from HQ's own machine",
    "loopback": "from HQ's own machine",
}


def last_from(source: str) -> ArrivalPart | None:
    """The last request that came to HQ from ``source`` within the window, and how."""

    found = _current().get(source)
    return {"last_seen": found.last_seen.isoformat(), "how": _how(found)} if found is not None else None


@projected
def _current() -> dict[str, Arrival]:
    """Each arrival within the window by its source, read once for every machine a list shows."""

    return {each.source: each for each in Arrival.objects.filter(last_seen__gt=timezone.now() - WINDOW)}


def _how(arrival: Arrival) -> str:
    way = _CARRIED.get(arrival.carried) or _CHANNELS.get(arrival.channel, "from an address HQ cannot place")

    # A proxy on HQ's own machine is how every request arrives.
    if not arrival.forwarded_by or network_of(arrival.forwarded_by) == "loopback":
        return way
    return f"{way}, through the proxy at {arrival.forwarded_by}"
