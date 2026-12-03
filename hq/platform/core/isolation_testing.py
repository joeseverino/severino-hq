"""What each test of a run starts from beyond its database: the process caches,
the agent limits, the controller's markers, when HQ was last used and the
clock, isolated as the rows are."""

import contextlib
import functools
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import LazyImportType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import mock

from django.conf import settings
from django.core.cache.backends import base as cache_base, db as cache_db
lazy import jwt

from hq.config.sandbox import DOORBELL
lazy from hq.platform.application import (
    agent_limits,
    automation_adoption,
    cadence,
    derivations,
    plugins,
    process_caches,
)

if TYPE_CHECKING:
    from hq.platform.application.agent_limits import Limits


# What mock's patches left by before this process wrapped it.
_left_by = None


def patches_leave_no_copy() -> None:
    """When a ``mock.patch`` ends, no module still holds its mock under the name it patched or an alias of it.

    Imports are lazy (``hq.config.imports``): ``from .domains import
    all_domains`` binds when the name is first used, or when its module first
    loads, and either can happen while a test patches ``domains.all_domains``.
    The importer then holds the mock, which the patch never put there and so
    never takes back, and every later test in the process reads it. Each such
    copy is given back the patched name's own value, and each process cache
    holds again what it held as the patch began (``process_caches``).
    """

    global _left_by
    if _left_by is None:
        _left_by = mock._patch.__exit__
        mock._patch.__exit__ = _taking_back_copies(_left_by)
        # And the one every patch comes in by, so a module loaded before it
        # has its lazy aliases noted before the patch can bind them.
        mock._patch.__enter__ = _noting_aliases(mock._patch.__enter__)


def _noting_aliases(enter):
    @functools.wraps(enter)
    def entering(patcher):
        _read_new_modules()
        patcher.held = [cached.held for cached in process_caches.KEPT]
        return enter(patcher)

    return entering


def _taking_back_copies(leave):
    @functools.wraps(leave)
    def leaving(patcher, *exc_info):
        name = patcher.attribute
        started = patcher.is_started
        target = patcher.target if started else None
        replaced = _held(target, name) if started else None
        try:
            return leave(patcher, *exc_info)
        finally:
            if started:
                _give_back(name, replaced, _held(target, name))
                # A cache first made while the patch held starts empty.
                began = getattr(patcher, "held", [])
                for index, cached in enumerate(process_caches.KEPT):
                    cached.held = began[index] if index < len(began) else None

    return leaving


def _held(target: object, name: str) -> object:
    """What ``target`` holds under ``name``, read from its namespace first as
    mock reads an original, so a lazy import put back stays unimported: its
    module may be one this environment lacks."""

    try:
        namespace = vars(target)
    except TypeError:
        return getattr(target, name, None)
    return namespace[name] if name in namespace else getattr(target, name, None)


def _give_back(name: str, replaced: object, original: object) -> None:
    _read_new_modules()
    for module in list(sys.modules.values()):
        # An entry can be a stand-in with no namespace (None blocks an import).
        with contextlib.suppress(TypeError):
            if vars(module).get(name) is replaced:
                vars(module)[name] = original
    for key, alias in tuple(_aliased.get(name, ())):
        with contextlib.suppress(TypeError):
            namespace = vars(sys.modules.get(key))
            if namespace.get(alias) is replaced:
                namespace[alias] = original


# The modules read for aliases, by name; and each name a lazy import binds
# under another (``from x import f as g``), with each module and the name it
# binds there.
_read: set[str] = set()
_last_read: tuple[int, str | None] = (0, None)
_aliased: dict[str, set[tuple[str, str]]] = {}


def _read_new_modules() -> None:
    """Note each name a module loaded since the last patch came or went
    imports lazily under another. A bound name keeps no record of the name it
    came in under, so this reads the lazy objects still waiting, which name
    it as ``<lazy_import 'x.f'>``. So a module that first loads while the name
    it aliases is patched, and binds the alias then, keeps the mock."""

    global _last_read
    # A module loads at the end of sys.modules, so an unchanged count and
    # last entry mean none loaded since.
    mark = (len(sys.modules), next(reversed(sys.modules), None))
    if mark == _last_read:
        return
    _last_read = mark
    for key in sys.modules.keys() - _read:
        _read.add(key)
        with contextlib.suppress(TypeError):
            for bound, value in tuple(vars(sys.modules.get(key)).items()):
                if isinstance(value, LazyImportType):
                    imported = repr(value).split("'")[1].rpartition(".")[2]
                    if imported != bound:
                        _aliased.setdefault(imported, set()).add((key, bound))


_markers: tuple[int, Path] | None = None


def own_markers() -> Path:
    """This process's directory of the doorbells, with their setting pointed
    into it.

    The run's own directory is every worker's, so a doorbell one worker's
    test rang would be found rung by another's. Keyed by process, since a
    forked worker inherits its parent's.
    """

    global _markers
    if _markers is None or _markers[0] != os.getpid():
        directory = Path(tempfile.mkdtemp(prefix="markers-"))
        setattr(settings, DOORBELL[0], str(directory / DOORBELL[1]))
        _markers = (os.getpid(), directory)
    return _markers[1]


def _markers_held() -> dict[str, tuple[bytes, int]]:
    return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in own_markers().iterdir()}


def _hold_markers(held: dict[str, tuple[bytes, int]]) -> None:
    """Leave exactly ``held`` in the markers directory, each as old as it was."""

    for path in own_markers().iterdir():
        path.unlink(missing_ok=True)
    for name, (content, mtime) in held.items():
        path = own_markers() / name
        path.write_bytes(content)
        os.utime(path, ns=(mtime, mtime))


# How far HQ's clock moves at each read in a test, unless one holds it still.
TICK = timedelta(microseconds=1)

# One of PyJWT's checks of a token's times: the decoder, the claims, now and the leeway.
type _TimeCheck = Callable[[Any, dict[str, Any], float, float], None]


class _Clock:
    """HQ's clock in a test: held at a moment and a ``TICK`` on at each read,
    so how long a run takes never shows in what a test writes or reads, while
    its acts keep their order."""

    at = datetime.min.replace(tzinfo=UTC)
    step = TICK

    def __call__(self) -> datetime:
        self.at += self.step
        return self.at

    def shift(self, by: timedelta) -> None:
        """Move the clock on ``by``, as that much time passing would."""

        self.at += by

    def holding(self, check: _TimeCheck) -> _TimeCheck:
        """``check``, one of PyJWT's checks of a token's times, made at this clock's moment."""

        return lambda pyjwt, claims, now, leeway: check(pyjwt, claims, self().timestamp(), leeway)


_CLOCK = _Clock()


def _held_now() -> datetime:
    """The held clock as Django's own machinery reads it, never counted as a derivation's read."""

    return derivations._django_now()


def _hold_clock() -> None:
    """Every reader of HQ's clock reads the one ``derivation_testing``
    holds, ``_CLOCK`` unless a test holds another: Django's (``timezone.now``
    and every field's default, through ``derivations._django_now``), the
    derived cache's expiry, which Django stamps from ``time.time`` and checks
    against the ``timezone.now`` it bound at import
    (``django/core/cache/backends/base.py`` and ``db.py``), and PyJWT's checks
    of a token's ``iat``, ``nbf`` and ``exp``, whose ``now`` it reads from the
    wall (``jwt/api_jwt.py``, ``_validate_claims``) and takes no other way."""

    if derivations._django_now is _CLOCK:
        return
    derivations._django_now = _CLOCK
    # django-stubs leave out the names these modules import.
    cache_base.time = SimpleNamespace(time=lambda: _held_now().timestamp())  # type: ignore[attr-defined]
    cache_db.tz_now = _held_now  # type: ignore[attr-defined]
    for name in ("_validate_iat", "_validate_nbf", "_validate_exp"):
        setattr(jwt.PyJWT, name, _CLOCK.holding(getattr(jwt.PyJWT, name)))


@contextlib.contextmanager
def clock_still(at: datetime | None = None) -> Iterator[_Clock]:
    """HQ's clock held still for the block, at ``at`` or where it stands, and
    moved only by the ``shift`` of the clock it yields."""

    if at is not None:
        _CLOCK.at = at
    _CLOCK.step = timedelta(0)
    try:
        yield _CLOCK
    finally:
        _CLOCK.step = TICK


def fresh() -> None:
    """Leave this process as a new one starts: no catalog adopted, as the
    rolled back database holds none, no question remembered, a new set of agent
    limits, no controller's markers and the clock held at the moment the class
    begins.

    The suite calls it before each class sets up (``run_report.ClassTimedSuite``),
    the one point every class passes whatever the class before it did: its
    tests may never have started (a setup that stopped, a skip) or its
    teardown may have written. A new set of limits rather than an emptied
    one: a call a test left running gives its slot back to the set it took it
    from.
    """

    automation_adoption.forget()
    derivations.forget()
    agent_limits._LIMITS = agent_limits.Limits()
    cadence._used = None
    _hold_markers({})
    _hold_clock()
    _CLOCK.at, _CLOCK.step = datetime.now(tz=UTC), TICK


class CompositionIsolation:
    """Make the adopted catalog and remembered questions, and the agent limits,
    the controller's markers and the clock every request shares, obey the same per-test isolation as the database.

    The limits, markers and clock are isolated as ``setUpTestData`` rows are:
    each class sets up on a fresh process (``fresh``), and each of its tests
    gets a copy of what that setup left, so a stream an estate opens, a
    doorbell it rings or a lease it grants in ``setUpClass`` reaches every
    test of the class as it stood the moment setup ended, and nothing one test
    takes, writes or waits reaches the next.
    """

    _class: type | None = None
    _class_limits: Limits | None = None
    _class_markers: dict[str, tuple[bytes, int]] | None = None
    _class_moment: datetime = _CLOCK.at
    _class_used: datetime | None = None

    def startTest(self, test):
        automation_adoption.forget()
        # Admitting forgets every question, so it happens here, never mid-test.
        plugins.composition()
        derivations.forget()
        if type(test) is not self._class:
            # The first of its class: what the set holds is what its setup left.
            self._class, self._class_limits = type(test), agent_limits.limits()
            self._class_markers = _markers_held()
            self._class_moment, self._class_used = _CLOCK.at, cadence._used
        else:
            _hold_markers(self._class_markers or {})
            cadence._used = self._class_used
            _CLOCK.at, _CLOCK.step = self._class_moment, TICK
        agent_limits._LIMITS = _copied(self._class_limits)
        return super().startTest(test)


def _copied(limits: agent_limits.Limits) -> agent_limits.Limits:
    """A set holding what ``limits`` holds, each count its own and behind a lock of its own."""

    copied = agent_limits.Limits.__new__(agent_limits.Limits)
    with limits._lock:
        held = vars(limits)
        copied.__dict__.update(
            {name: dict(value) if isinstance(value, dict) else value for name, value in held.items()}
        )
    copied._lock = threading.Lock()
    return copied
