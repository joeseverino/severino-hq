"""Whether the work in hand reads private fields as a demo's stand-ins or as stored.

It imports nothing of HQ's, so what everything else stands on, the database
engine and the projection, can ask it.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True, eq=False)
class Demo:
    """One reading of private fields for a browser that asked for stand-ins:
    whether each reads as its stand-in or as stored, and whether any was read."""

    showing: bool
    told: bool = False


# Set per request from the session of the one browser that turned the mode on,
# so it cannot follow an operator to another device, reach the API or the MCP,
# or be left on for somebody else. Nothing is written, so leaving it on costs a
# page refresh rather than a restore.
_DEMO: ContextVar[Demo | None] = ContextVar("hq_demo", default=None)


@contextmanager
def demo_scope(showing: bool) -> Iterator[Demo | None]:
    """Show stand-ins for the duration of one request or call."""

    demo = Demo(showing=True) if showing else None
    with _DEMO.set(demo):
        yield demo


@contextmanager
def stored_values() -> Iterator[Demo | None]:
    """Read every private field as stored within the block, demo or not: what
    decides, writes or queries runs here, and nothing in it is shown.

    Yields the demo it suspends, whose ``told`` says a private value was read,
    so words made in the block may hold one; None outside a demo.
    """

    current = _DEMO.get()
    if current is None or not current.showing:
        yield current
        return
    stored = Demo(showing=False)
    with _DEMO.set(stored):
        yield stored


def current_demo() -> Demo | None:
    """The demo in progress, or None: what a private field asks as it is read,
    and what a read is shared within."""

    return _DEMO.get()


def showing_demo() -> bool:
    """Whether a private field read now answers its stand-in."""

    current = _DEMO.get()
    return current is not None and current.showing
