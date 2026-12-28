"""One health rule for every service: the list's State, the page's Health, the API.

A declared service is as healthy as its parts. HQ's own name is up while it
answers the request asking, and stands as the ``hq`` record does when a
problem about HQ needs acting on (``hq_context.hq_problems``). A name nothing declares stands as what
its path leads to does.
"""

from dataclasses import dataclass
from typing import Any

from hq.platform.application.labels import Listed, capfirst, prose

from .absence import NOT_CHECKED
from .containers.state import ContainerState
from .freshness import NOT_READ, OUT_OF_DATE
from .labels import say
from .projection import projected
from .tone import Phrase, Tone
from .ui import counted, ended
lazy from . import hq_context
lazy from .moments import when
lazy from .paths import reads_every_route, unserved
lazy from .security import INTERNAL_INTERFACE, Capability, Principal
lazy from .whereabouts import nothing_on


@dataclass(frozen=True, slots=True)
class Health:
    # None when nothing reads its health.
    state: Tone | None
    label: str
    detail: str | Listed[str] = ""
    # Each part of a label that counts several kinds, in its own tone, so a
    # row says them as separate states that wrap between them.
    counts: tuple[tuple[Tone, str], ...] = ()

    @property
    def tone(self) -> Tone:
        """The state as a tone: no health reading is neutral."""

        return self.state or Tone.NEUTRAL

    @property
    def parts(self) -> tuple[tuple[Tone, str], ...]:
        """The states a row draws: each count, or the label alone."""

        return self.counts or ((self.tone, self.label),)


def service_health(service: Any, *, own_findings: bool = True) -> Health:
    """The health of one listed service.

    ``own_findings=False`` leaves HQ's findings out, for the topology the
    findings are derived from.
    """

    if not service.is_hq and (down := _down(service.container)) is not None:
        found = _as_last_read(down, service)
    elif service.declared_claims:
        found = _as_last_read(_declared(service), service)
    elif service.is_hq:
        found = Health(Tone.GOOD, "Up")
    else:
        return _as_routed(service)
    return _with_own_findings(found) if service.is_hq and own_findings else found


def _down(running: Any) -> Health | None:
    """That the container the name leads to does not run, whatever else is in place."""

    if running is None or running.state.running or running.state is ContainerState.NOT_READ:
        return None
    return Health(running.state.behind_a_name, capfirst(running.state.label))


def _declared(service: Any) -> Health:
    """Worst news first, with a live failure outranking a wiring gap.

    A declared part that was working and is not is serious; a name never fully
    wired, or whose parts no controller has confirmed yet, needs attention.
    """

    faults = counted(len(service.faults), "setup problem", "setup problems") if service.faults else ""
    states = {facet.state for facet in service.facets}
    if Tone.SERIOUS in states:
        return Health(Tone.SERIOUS, "Has a problem", faults)
    if service.faults:
        return Health(Tone.ATTENTION, "Incomplete", faults)
    if Tone.ATTENTION in states:
        # Which parts, so the word comes with the thing to go and look at.
        waiting = [facet.label for facet in service.facets if facet.state == Tone.ATTENTION]
        return Health(Tone.ATTENTION, "Not checked yet", ", ".join(waiting))
    return _as_routed(service)


def _as_routed(service: Any) -> Health:
    """What the name's path leads to, as HQ last read it.

    HQ reads records, never a request, so green is only for something read
    running, and what HQ reads nothing of is not checked.
    """

    route = service.path.primary
    if route is None:
        if reads_every_route("dns", name=service.hostname):
            return Health(None, "No DNS record")
        return Health(None, NOT_READ, " ".join(map(ended, service.path.gaps[-1:])))
    if machine := unserved(service.hostname, route):
        return Health(Tone.ATTENTION, "Nothing serves it", f"No site for it on {machine}")
    end = route.forwards[-1] if route.forwards else None
    if end is not None and end.container:
        return _running(service.container)
    if end is not None and end.machine and nothing_on(end.machine, end.address):
        return Health(Tone.ATTENTION, "Nothing on that port", f"{end.address} on {end.machine}")
    return Health(None, NOT_CHECKED.head)


def _running(running: Any) -> Health:
    """What the container behind the proxy was last read doing: its own health
    check where it has one, else whether it runs."""

    if running is not None and running.state is ContainerState.NOT_READ:
        return Health(None, NOT_READ, ended(running.status))
    check = running.check if running is not None else None
    if check is not None:
        return Health(check.tone, capfirst(check.said))
    return (
        Health(Tone.GOOD, "Running")
        if running is not None and running.state.running
        else Health(None, NOT_CHECKED.head)
    )


def _as_last_read(found: Health, service: Any) -> Health:
    """A health whose route was read from an out-of-date reading
    (``freshness``) is what it was when last read, never a live state."""

    route = service.path.primary
    stale = route.stale_reading if route is not None else None
    if stale is None or found.state is None:
        return found
    said = say(t"{Phrase(found.label)} when last read, {when(stale.observed_at)}.")
    return Health(
        Tone.SERIOUS if found.state == Tone.SERIOUS else Tone.ATTENTION,
        OUT_OF_DATE,
        prose(said, found.detail),
    )


def _with_own_findings(found: Health) -> Health:
    """HQ's health, worsened by the problems about HQ itself, in the words the
    ``hq`` record says them.

    A word that is not already a problem gives way to that count: "Health
    check passing" drawn in the attention tone would contradict itself.
    """

    problems = _hq_problems()
    tone, said = hq_context.status(problems)
    if not tone.acted_on:
        return found
    if found.state in (Tone.ATTENTION, Tone.SERIOUS):
        return Health(Tone.worst((found.state, tone)), found.label, prose(found.detail, ended(said)))
    return Health(tone, said, found.detail, counts=hq_context.counts(problems))


@projected
def _hq_problems() -> tuple[Any, ...]:
    reader = Principal("hq-health", INTERNAL_INTERFACE, frozenset({Capability.READ}))
    return hq_context.hq_problems(reader)
