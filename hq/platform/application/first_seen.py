"""When each open item of Notifications was first seen.

An item is derived from what holds now, so on its own it never says since
when. A controller report is followed, at most once a cadence of
``freshness.FIRST_SEEN``, by one look at what is open (``note_open``), and a
page only reads what a look recorded. An item open at the first look ever, or appearing after a gap with
no look, began at a time nobody recorded, so it keeps no date.
"""

from collections.abc import Iterable
from datetime import datetime

from django.utils import timezone

from .freshness import FIRST_SEEN as READING_KEY, freshness
from .moments import moment
from .readings import record, stored
lazy from . import derived_inputs

# What the last look missed that the one before it held, each with its start.
MISSED = f"{READING_KEY}.missed"


def recorded() -> dict[str, datetime]:
    """Every open item whose start is known, by what it is about. One read."""

    return dict(derived_inputs.first_seen_at())


def stored_dates() -> dict[str, datetime]:
    found = stored(READING_KEY)
    seen = found.value if found is not None and isinstance(found.value, dict) else {}
    return {key: at for key, at in ((key, moment(stamp)) for key, stamp in seen.items()) if at}


# When this process last knew of a look, so a report that follows one closely
# asks the database nothing. The stored reading stays the authority.
_looked: list[datetime] = []


def look_due() -> bool:
    """Whether the last look is old enough for another. At most one read."""

    if _looked and _looked[0] <= timezone.now() and not freshness(READING_KEY, _looked[0]).due:
        return False
    found = stored(READING_KEY)
    if found is None or freshness(READING_KEY, found.observed_at).due:
        return True
    _looked[:] = [found.observed_at]
    return False


def note_open(keys: Iterable[str], *, now: datetime | None = None) -> None:
    """Record which items are open at this look.

    An item already recorded keeps what it has. A new one is dated now when
    the look before this one is not yet out of date. One missing from one
    look, as when a reading failed once, keeps its start; one a second look
    misses too is forgotten, so it is dated again if it returns.
    """

    now = now or timezone.now()
    found = stored(READING_KEY)
    known = dict(found.value) if found is not None and isinstance(found.value, dict) else {}
    missed = held.value if (held := stored(MISSED)) is not None else {}
    watched = found is not None and not freshness(READING_KEY, found.observed_at).stale
    stamp = now.isoformat() if watched else None
    seen = {key: (missed | known).get(key, stamp) for key in keys}
    record(READING_KEY, seen, observed_at=now)
    record(MISSED, {key: at for key, at in known.items() if key not in seen}, observed_at=now)
    _looked[:] = [now]
