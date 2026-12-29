"""One health rule for every service: the list's State, the page's Health, the API.

A declared service is as healthy as its parts. HQ's own name is up while it
answers the request asking, and a problem of HQ or its machine is that one's
page's to say. A name nothing declares stands as what its path leads to does.
"""

from dataclasses import dataclass
from typing import Any

from hq.platform.application.labels import Listed, capfirst, prose

from .absence import NOT_CHECKED
from .containers.state import ContainerState
from .freshness import NOT_READ, OUT_OF_DATE
from .labels import say
from .tone import Phrase, Tone
from .ui import counted, ended
lazy from .derived_inputs import sites_answered
lazy from .moments import when
lazy from .paths import reads_every_route, unserved
lazy from .whereabouts import nothing_on


@dataclass(frozen=True, slots=True)
class Health:
    # None when nothing reads its health.
    state: Tone | None
    label: str
    detail: str | Listed[str] = ""

    @property
    def tone(self) -> Tone:
        """The state as a tone: no health reading is neutral."""

        return self.state or Tone.NEUTRAL


def service_health(service: Any) -> Health:
    """The health of one listed service."""

    if not service.is_hq and (down := _down(service.container)) is not None:
        return _as_last_read(down, service)
    if service.declared_claims:
        return _as_last_read(_declared(service), service)
    return Health(Tone.GOOD, "Up") if service.is_hq else _as_routed(service)


def _last_answer(name: str) -> Health | None:
    """How a site nothing reads the health of answered as its server last
    asked it, None where none did. An answer is of that moment, never a live state."""

    for site, at, answered, _led in sites_answered():
        if site == name:
            asked = say(t"Last asked {when(at)}.")
            return Health(None, "Answered", asked) if answered else Health(Tone.ATTENTION, "Did not answer", asked)
    return None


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
    """What the name's path was read leading to, else how its site last answered."""

    found = _as_read(service)
    # A container that is read says more, the last of it included.
    silent = found.state is None and service.container is None
    return (_last_answer(service.hostname) if silent else None) or found


def _as_read(service: Any) -> Health:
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
        return Health(Tone.ATTENTION, "No proxy host", f"On {machine}")
    end = route.forwards[-1] if route.forwards else None
    if end is not None and end.container:
        return _running(service.container)
    if end is not None and end.machine and nothing_on(end.machine, end.address):
        return Health(Tone.ATTENTION, "No container", f"{end.address} on {end.machine}")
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
