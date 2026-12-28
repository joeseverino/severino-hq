"""What HQ's background passes cost it, as a process that kept its answers would have counted."""

from time import monotonic

from hq.platform.application import passes
from hq.platform.application.passes import Derived, Tally


def passed() -> None:
    """The passes of a busy hour, in a process that has run for longer."""

    answers = {
        "infrastructure.topology": Derived(38, 31, 3.92),
        "infrastructure.findings": Derived(41, 29, 2.38),
        "infrastructure.relations": Derived(19, 17, 0.61),
        "dashboard.snapshot": Derived(41, 12, 0.44),
        "notifications.raised": Derived(41, 29, 0.27),
        "calendar.deploys": Derived(74, 70, 0.21),
    }
    passes.PASSES = passes.Passes(since=monotonic() - 2 * passes.KEPT.total_seconds())
    passes.PASSES.keep(Tally(212, 11.4, answers))
