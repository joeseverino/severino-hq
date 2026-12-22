"""Asking for a page's own readings when somebody opens it.

Whoever opened a page about one machine, service or record is looking at its
readings now, so it asks for what it is assembled from
(``partials/_visit_refresh.html``'s rules). It names only its subject, never a connection or a kind, so this
cannot become a way to make HQ call its providers. This decides when to ask and
for what; ``cadence.ask`` asks and ``asks.read_standing`` follows.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.models import ManagedResource, ProviderConnection
from hq.domains.control_plane.names import HOSTNAME_LENGTH
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import FIREWALL_KIND, TAILNET_LOCK_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND, TAILNET_POLICY_KIND
lazy from hq.domains.control_plane.providers import LOGGING_IN

from .asks import Asked, AskedAnswer, Standing, read_standing
from .cadence import ask, controller_standing, swept
from .command_fields import Describe
from .freshness import PAGE_VISIT, freshness
from .pages import PageVisit
from .read_requests import ForcedRead, forced_reads
from .record_errors import RecordNotFound
lazy from . import machines
lazy from .connections.credential_sight import fed_kinds
lazy from .connections.security import ingress_kinds
lazy from .entity_links import entity_link
lazy from .facts import kinds_tried
lazy from .inbound_events import covers
lazy from .service_list import listed_service
lazy from .services import alias_target


@dataclass(frozen=True, slots=True)
class Reads:
    """The kinds one page is assembled from."""

    kinds: tuple[str, ...] = ()


def askable(kind: str) -> bool:
    """Whether opening a page may ask for ``kind``.

    The sweep must read it, or the request is never answered and forces sweeps
    until it expires. And its reader must not log in to a machine: a host
    counts its logins, so those are left to the sweep's own clock. A kind
    nothing declares is neither, so it is not asked for, nor one events keep
    current.
    """

    return swept(kind) and not covers(kind) and kind not in LOGGING_IN


def _machine_reads(name: str) -> Reads | None:
    """A machine is read through the connections that reach it: what their
    credentials read is what its page is made of."""

    found = machines.machine(name)
    if found is None:
        return None
    providers = sorted(
        set(
            ProviderConnection.objects.filter(connection_ref__in=found.reached_by)
            .exclude(provider="")
            .values_list("provider", flat=True)
        )
    )
    return Reads(tuple(dict.fromkeys(kind for provider in providers for kind in fed_kinds(provider))))


def _service_reads(hostname: str) -> Reads | None:
    """A service is read through the kinds its declarations are."""

    if not entity_link("service", hostname).url:
        return None
    service = listed_service(alias_target(hostname) or hostname)
    return Reads(tuple(sorted({claim.kind for facet in service.facets for claim in facet.claims})))


def _resource_reads(key: str) -> Reads | None:
    """A record is read as its kind: a container's state and the verbs its
    page offers come from the sweep of containers."""

    kind = ManagedResource.objects.filter(key=key).values_list("kind", flat=True).first()
    return None if kind is None else Reads((kind,))


def _connection_reads() -> Reads:
    """How this request reaches HQ is read from the tailnet (the device, its
    peering and the policy), the containers (the one HQ answered from) and
    what the posture checks judge. Never GitHub: the deploy-approval check is
    left to the sweep, so opening the panel costs no GitHub call."""

    return Reads(
        (TAILNET_KIND, TAILNET_POLICY_KIND, CONTAINER_KIND, FIREWALL_KIND, TAILNET_LOCK_KIND, *ingress_kinds())
    )


# A page about no one thing, by name, and what it is assembled from: the
# dashboard's queue says what GitHub holds, so opening it asks GitHub again.
PAGES: dict[str, Callable[[], Reads]] = {
    "dashboard": lambda: Reads((REPOSITORY_KIND,)),
    "connection": _connection_reads,
}


def _page_reads(name: str) -> Reads | None:
    found = PAGES.get(name)
    return found() if found else None


SUBJECTS: dict[str, Callable[[str], Reads | None]] = {
    "machine": _machine_reads,
    "service": _service_reads,
    "resource": _resource_reads,
    "page": _page_reads,
}


def reads_of(subject: str, name: str) -> Reads | None:
    """What the page for ``subject`` ``name`` is assembled from; None when HQ
    has no such page."""

    lookup = SUBJECTS.get(subject)
    return lookup(name) if lookup and name else None


def _whole_reads() -> list[ForcedRead]:
    """The pending reads that read all of what they name. A page is assembled
    from whole kinds, so a read narrowed to one subject (one repository an
    event or a scan names) neither answers it nor stands for its ask."""

    return [read for read in forced_reads() if not read.subject]


def _due(kinds: tuple[str, ...], now: datetime) -> list[str]:
    """The kinds old enough to ask for again, not already asked for."""

    asked = {read.kind for read in _whole_reads() if read.kind}
    # Judged by the last attempt, not the last reading that worked: a provider
    # that is down or refusing stores nothing new, and judged by its last good
    # reading it would be due again the moment it was asked, without end.
    attempted = kinds_tried()
    return [
        kind
        # One no sweep has stored cannot be answered, so it is not asked for.
        for kind in kinds
        if kind in attempted and kind not in asked and askable(kind) and freshness(PAGE_VISIT, attempted[kind]).due
    ]


def page_visit(subject: str, name: str) -> PageVisit | None:
    """The ask a page about one thing draws, where a controller will read what
    it asks for; None where none will, so the page promises no refresh."""

    return PageVisit(subject, name) if controller_standing().takes_reads else None


def worth_asking(subject: str, name: str) -> bool:
    """Whether opening the page would ask for anything now. A page that
    renders its ask only then posts nothing on a visit that would read nothing."""

    if not controller_standing().takes_reads:
        return False
    reads = reads_of(subject, name)
    return bool(reads and _due(reads.kinds, timezone.now()))


def _watching(kinds: tuple[str, ...]) -> tuple[list[str], datetime | None]:
    """Of ``kinds``, the ones a read request is still waiting on, and when the
    earliest of those was asked for."""

    waiting: dict[str, datetime] = {}
    for read in _whole_reads():
        for kind in (read.kind,) if read.kind else read.kinds or ():
            waiting[kind] = min(read.requested_at, waiting.get(kind, read.requested_at))
    found = [kind for kind in kinds if kind in waiting]
    return found, min((waiting[kind] for kind in found), default=None)


class VisitRefreshed(AskedAnswer):
    """How the readings behind a page stand, and where to follow them while one is read."""

    requested: Annotated[
        list[str],
        Describe("The readings this call asked for, by type; empty when none was due or no controller is near."),
    ]


def _standing(kinds: tuple[str, ...]) -> Standing:
    watching, asked = _watching(kinds) if kinds else ([], None)
    return Standing() if asked is None else read_standing(watching, asked)


def visit_standing(subject: str, name: str) -> Standing:
    """How the readings the page for ``subject`` ``name`` is assembled from
    stand, as its visit draws them (``partials/_visit_refresh.html``)."""

    reads = reads_of(subject, name)
    return _standing(reads.kinds if reads else ())


def _answer(requested: list[str], kinds: tuple[str, ...]) -> VisitRefreshed:
    """How the page's readings stand."""

    return {**Asked(_standing(kinds)).answer(), "requested": requested}


VISIT_REFRESH = "visit.refresh"
# The read set a visit's readings land in, which its control follows while they are under way (``core.live``).
FOLLOWS = "estate"


@dataclass(frozen=True, slots=True)
class VisitRefreshCommand:
    """The page that was opened: what it is about, and which one."""

    subject: Annotated[str, Describe(api="What type of page was opened.")]
    # A hostname is the longest thing a page is named by.
    name: Annotated[str, Field(max_length=HOSTNAME_LENGTH), Describe(api="Which one.")]


def request_visit_refresh(command: VisitRefreshCommand) -> VisitRefreshed:
    """Ask for the readings behind one page that are due.

    Asks for nothing, and promises nothing, while no controller is arriving to
    read it: a request then would force sweeps when it returns, for a page
    that has long been closed.
    """

    reads = reads_of(command.subject, command.name)
    if reads is None:
        raise RecordNotFound("HQ has no such page.")
    if not controller_standing().takes_reads:
        return _answer([], ())
    requested = _due(reads.kinds, timezone.now())
    if requested:
        ask(reads=requested, activity=True)
    return _answer(requested, reads.kinds)
