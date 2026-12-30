"""The example estate: a small, well-run homelab, the one HQ is shown with.

Used by the showcase and standard data sets, the rendered-page and export
tests and, with crowding laid on top, the browser gate's crowded set; HQ
itself never reads it. Each thing left to point out is a named constant beside
the records it seeds, so the browser gate reads the page it changes.
"""

from django.contrib.auth import get_user_model
from django.utils import timezone

from hq.platform.application import cadence, denials, first_seen, freshness, pins, problems, roles
from hq.platform.application.references import Kind
from hq.platform.application.worker_findings import ON_WORKERS_DEV
from hq.platform.core.models import LinkedAccount
from hq.platform.core.network import SOCKET_PEER

from . import (
    agents,
    automation,
    docker,
    events,
    failures,
    history,
    infra,
    network,
    passes,
    records,
    rehearsals,
    site_steps,
    web,
    work,
)
from .names import HQ, LAPTOP, OWNER, OWNER_NAME, OWNER_USERNAME, PROXY, SSO, ZONE

# What the estate leaves to point out beside the agent's held change, each as
# its finding is keyed (its rule, its subject and the one thing on it): the
# release Renovate has yet to open, and the site's Worker, still answering on
# workers.dev (``network.zone``).
LEFT_ON_PURPOSE = (*work.LEFT_ON_PURPOSE, (ON_WORKERS_DEV, Kind.SERVICE.of(ZONE), network.SITE_WORKER))

# The services the operator starred, to keep at the top of the list.
FAVORITES = (HQ, "photos.example.com")

__all__ = ("LEFT_ON_PURPOSE", "REQUEST", "SSO", "build", "example_owner", "seed")

# A reader's browser on the laptop, forwarded by the proxy, over HTTPS, as the
# forwarded-header middleware hands it on: the caller resolved, the proxy kept
# as the peer.
REQUEST = {
    "HTTP_HOST": HQ,
    "REMOTE_ADDR": LAPTOP,
    SOCKET_PEER: PROXY,
    "HTTP_X_FORWARDED_FOR": LAPTOP,
    "HTTP_X_FORWARDED_PROTO": "https",
    "HTTP_X_FORWARDED_HOST": HQ,
}


def example_owner():
    """The user a page is rendered for when no operator signed up: the estate's owner."""

    first, last = OWNER_NAME
    owner = get_user_model().objects.create_user(
        username=OWNER_USERNAME, email=OWNER, password=None, first_name=first, last_name=last
    )
    roles.give_operator(owner)
    return owner


def build(owner):
    """The estate, owned by ``owner``: its records, the GitHub
    account they connected, and their favorites."""

    with history.dated(owner):
        LinkedAccount.objects.create(
            user=owner,
            provider=LinkedAccount.Provider.GITHUB,
            login=work.OWN_ACCOUNT[1],
            account_id=work.OWN_ACCOUNT[0],
            # A grant only a controller could open, which none here does.
            grant="hq2.example.example",
        )
    seed(owner=owner)
    for hostname in FAVORITES:
        pins.toggle(owner, pins.SERVICE, hostname)


def seed(owner=None):
    """Every record of the estate, written into an empty database, the hand-kept
    ones by ``owner`` (``history.dated`` says who when none is named)."""

    with automation.numbered():
        _seed(owner)


def _seed(owner):
    # Refusals this process counted into another database's rows count for none here.
    denials.forget()
    with history.dated(owner):
        # The controller checked in a moment ago; a fresh install's never has.
        cadence.note_controller()
        records.projects()
        infra.declare()
        infra.connections()
        infra.proxy()
        infra.host()
        docker.containers()
        network.adguard()
        network.zone()
        network.tailnet()
        work.repositories()
        work.units()
        rehearsals.walked()
        passes.passed()
        work.releases()
        events.told()
        work.jobs()
        records.calendar()
        records.money()
        web.pages()
        web.analytics()
        web.contact()
        agents.seen(owner)
        failures.raised(owner)
        # A second machine HQ manages, an exit node whose Caddy serves a name.
        infra.edge()
    history.exported()
    history.archived()
    history.settle()
    agents.lately(owner)
    site_steps.loaded(owner)
    # Last, so no later step's claim takes the run left waiting.
    automation.runs(owner)
    looked()


def looked():
    """HQ's look at its notifications, a cadence ago as a running HQ's is, so each item open now says since when."""

    first_seen.note_open((), now=timezone.now() - freshness.cadence(freshness.FIRST_SEEN).every)
    problems.note_open_problems()
