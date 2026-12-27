"""Where a derived answer is kept, for ``derivations``: what it is stored
under and what stamps it, its reading back and its storing
(docs/Architecture.md, Derived once per change).
"""

import logging
import pickle
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from threading import Lock, local
from typing import Any, cast

from django.utils import timezone
lazy from django.core.cache import caches
lazy from django.db import OperationalError, connection, transaction

from hq.platform.core.demo_mode import stored_values
lazy from hq.platform.core.database import reads_before_writing, without_waiting
lazy from hq.platform.core.derived_cache import CACHE_ALIAS, DerivedDatabaseCache

logger = logging.getLogger("severino.derivations")


@dataclass(frozen=True, slots=True)
class Key:
    """Where a call's answer is stored (``slot``: its name and variant) and
    what an answer stored there must be stamped with to stand now: the
    revisions of its tables and the answers it is keyed on, and their sum
    over every table (``Revisions.total``), which orders it among the others,
    and the revisions of the tables that decide who may read what."""

    slot: str
    stamp: str
    total: int
    access: tuple[int, ...] | None


@dataclass(frozen=True, slots=True)
class Entry:
    """An answer as stored: the newest one for its name and variant."""

    stamp: str
    total: int
    access: tuple[int, ...] | None
    # The value pickled, so one read only to learn it no longer stands is never built.
    value: bytes
    until: datetime | None

    @property
    def standing(self) -> bool:
        """Whether its moment has yet to come."""

        return self.until is None or self.until > timezone.now()


def opened(entry: Entry) -> tuple[Any, datetime | None, bool]:
    """The value ``entry`` holds and its moment, and whether it could be read."""

    try:
        return pickle.loads(entry.value), entry.until, True  # noqa: S301 - pickled by this code, whose identity keys the cache
    except Exception:  # an unreadable cache is a miss, never an error page
        logger.exception("The derived cache could not be read; deriving instead.")
        return None, None, False


def pickled(value: Any) -> bytes | None:
    """``value`` as the threads waiting for it are handed it and as it is stored, None where it cannot be."""

    try:
        return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)
    except Exception:  # a value that cannot be stored is still the answer
        logger.exception("A derived value could not be stored.")
        return None


def store() -> DerivedDatabaseCache:
    return cast("DerivedDatabaseCache", caches[CACHE_ALIAS])


def entry_of(found: Any) -> Entry | None:
    return found if isinstance(found, Entry) and found.standing else None


# ----- Held until they are stored together --------------------------------------

# The answers derived and not stored yet, by slot: the newest of each, from
# every thread. Any thread is answered from here as from the table, so nobody
# derives one again for its being unstored. Only what the table's committed
# rows gave is held, so an answer of a write that rolls back never is.
_HELD: dict[str, Entry] = {}
_HELD_LOCK = Lock()


class _Thread(local):
    """Whether this thread is in a ``together`` block, whose end stores what it held."""

    together = False


_THREAD = _Thread()
_STORES: ContextVar[bool] = ContextVar("hq_derivation_stores", default=False)


@contextmanager
def storing() -> Iterator[None]:
    """Store what the block derives once its turn to write comes, waiting at
    most the connection's timeout and holding no lock meanwhile, and delete
    what has expired beside it: for work no reader waits on."""

    with _STORES.set(True):
        yield


@contextmanager
def together() -> Iterator[None]:
    """Store what the block derives in one transaction as it ends; a block
    inside another leaves it to that one."""

    outer, _THREAD.together = _THREAD.together, True
    try:
        yield
    finally:
        _THREAD.together = outer
        if not outer:
            _store_held()


def forget() -> None:
    """Hold no answer."""

    with _HELD_LOCK:
        _HELD.clear()


def stored(slot: str, stamp: str) -> Entry | None:
    """The answer kept at ``slot``, held or stored: the one under ``stamp``, else the newest."""

    # Held first: one is let go only once it is stored.
    held = entry_of(_HELD.get(slot))
    if held is not None and held.stamp == stamp:
        return held
    try:
        found = entry_of(store().get(slot))
    except Exception:  # an unreadable cache is a miss, never an error page
        logger.exception("The derived cache could not be read; deriving instead.")
        found = None
    kept = [each for each in (found, held) if each is not None]
    return max(kept, key=lambda each: (each.stamp == stamp, each.total), default=None)


def keep(key: Key | None, value: bytes | None, until: datetime | None) -> bool:
    """Keep the pickled value as the newest for its name and variant;
    whether it is there to be served again."""

    if key is None or value is None:
        return False
    if reads_before_writing():
        # Kept once the transaction commits, never in it: storing would take
        # the write lock for the rest of it, holding every writer back while it
        # derives, and fail it as stale where another committed since it
        # began. Its key is the revisions it read, so it stands after.
        transaction.on_commit(partial(keep, key, value, until), robust=True)
        return False
    entry = Entry(key.stamp, key.total, key.access, value, until)
    if not entry.standing:
        return False
    if connection.in_atomic_block:
        # Derived from rows not committed yet, so it commits or rolls back with
        # them, and nothing held before it is stored over it.
        with _HELD_LOCK:
            _HELD.pop(key.slot, None)
        return _wrote({key.slot: entry})
    with _HELD_LOCK:
        if (held := _HELD.get(key.slot)) is None or held.total <= entry.total:
            _HELD[key.slot] = entry
    if not _THREAD.together:
        _store_held()
    return True


def _store_held() -> None:
    """Store every answer held, whichever thread derived it, in one transaction.

    The pass and a walk wait for their turn to write. A request stores only if
    the write lock is free: waiting behind an import would hold the page for
    answers it already has. What it could not store stays held, and answers,
    until the next to store does."""

    if not _HELD or connection.in_atomic_block:
        return
    waits = _STORES.get()
    entries: dict[str, Entry] = {}
    try:
        with nullcontext() if waits else without_waiting(), stored_values(), transaction.atomic():
            # Read under the write lock, so no older answer lands on a newer one.
            entries = _HELD.copy()
            store().keep(entries)
            if waits:
                store().drop_expired()
    except OperationalError:
        if waits:
            logger.exception("Derived values could not be stored.")
        return
    except Exception:  # answers the cache refused are still answers, and are not offered to it again
        logger.exception("Derived values could not be stored.")
    with _HELD_LOCK:
        for slot, entry in entries.items():
            if _HELD.get(slot) is entry:
                del _HELD[slot]


def _wrote(entries: dict[str, Entry]) -> bool:
    """Whether the cache took ``entries``, in the transaction in progress."""

    try:
        # An answer made of a demo's stand-ins is kept under its own variant.
        with stored_values():
            store().keep(entries)
    except Exception:  # an answer the cache refused is still the answer
        logger.exception("A derived value could not be stored.")
        return False
    return True
