"""What the estate was told happened outside it: GitHub's deliveries and a
Cloudflare alert through the event listener, one it does not take, a unit
HQ's host saw fail, and Pocket ID's client change and sign-out through the
Worker on HQ's host."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.observations.cloudflare import ALERT_KIND, EDGE_CERTIFICATE_KIND
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import UNIT_JOB, UNIT_KIND
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND as POCKET_ID_API
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.provider_spec import LOGOUT_ARRIVAL
from hq.platform.application import readings
from hq.platform.application.inbound_events import channel
from hq.platform.application.read_requests import read_request_lifetime

from . import doors

# Each as a source sends it: who, what, about what, how long ago, and the readings it made due.
EVENTS = (
    (InboundSource.WORKER, GITHUB, "push", "example/hq", timedelta(minutes=4), (REPOSITORY_KIND,)),
    (
        InboundSource.WORKER,
        "cloudflare_api",
        "universal_ssl_event_type",
        "0123abcd",
        timedelta(minutes=9),
        (EDGE_CERTIFICATE_KIND, ALERT_KIND),
    ),
    (InboundSource.WORKER, GITHUB, "pull_request", "example/site", timedelta(hours=3), (REPOSITORY_KIND,)),
    (InboundSource.WORKER, GITHUB, "star", "example/hq", timedelta(hours=7), ()),
    (InboundSource.LOCAL, "pocket_id", "CLIENT_UPDATED", "Example client", timedelta(minutes=2), (POCKET_ID_API,)),
    (InboundSource.LOCAL, "pocket_id", LOGOUT_ARRIVAL, "example-person", timedelta(minutes=6), ()),
    (InboundSource.HOST, "host", f"{UNIT_JOB}.failed", "severino-hq-backup.service", timedelta(days=2), (UNIT_KIND,)),
)


def _store(number: int, source, provider: str, event: str, subject: str, age: timedelta, reads) -> None:
    now = timezone.now()
    InboundEvent.objects.create(
        provider=provider,
        event=event,
        subject=subject,
        delivery_id=f"00000000-0000-4000-8000-{number:012d}",
        source=source,
        received_at=now - age,
        applied_at=now - age,
        # A sign-out ends sessions, and makes nothing due to read.
        outcome=InboundOutcome.APPLIED if reads or event == LOGOUT_ARRIVAL else InboundOutcome.IGNORED,
        reads=list(reads),
    )


def told() -> None:
    """Each of ``EVENTS``, stored as the controller's bridge reports it, and
    each channel last heard as its latest event arrived; the listener a
    moment ago, as it says it is listening when nothing happens."""

    now = timezone.now()
    with doors.controller("events"):
        for number, each in enumerate(EVENTS, start=1):
            _store(number, *each)
    readings.record(readings.heartbeat(channel(InboundSource.WORKER)), {})
    readings.record(readings.heartbeat(channel(InboundSource.LOCAL)), {})
    host = min(age for source, *_, age, _reads in EVENTS if source == InboundSource.HOST)
    readings.record(readings.heartbeat(channel(InboundSource.HOST)), {}, observed_at=now - host)


def unread() -> None:
    """A push told a moment ago, and a unit's failure told longer ago than
    its ask forces a read, neither kind read since: so an event's way stands
    waiting on its read, and one stands not read."""

    lapsed = read_request_lifetime() + timedelta(minutes=1)
    with doors.controller("events"):
        _store(len(EVENTS) + 1, InboundSource.WORKER, GITHUB, "push", "example/site", timedelta(0), (REPOSITORY_KIND,))
        _store(
            len(EVENTS) + 2,
            InboundSource.HOST,
            "host",
            f"{UNIT_JOB}.failed",
            "severino-hq-secrets.service",
            lapsed,
            (UNIT_KIND,),
        )
    before = timezone.now() - lapsed - timedelta(minutes=1)
    ProviderInventory.objects.filter(kind__in=(REPOSITORY_KIND, UNIT_KIND)).update(read_at=before)
