"""What the estate was told happened outside it: GitHub's deliveries and a
Cloudflare alert through the event listener, one it does not take, a unit
HQ's host saw end, a container it saw start, and Pocket ID's client change
and sign-out through the Worker on HQ's host."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.inbound_spec import LOGOUT_ARRIVAL
from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.observations.cloudflare import ALERT_KIND, EDGE_CERTIFICATE_KIND
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED, DOCKER_CONTAINER, UNIT_JOB, UNIT_KIND
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND as POCKET_ID_API
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import inbound_testing, readings
from hq.platform.application.inbound_events import channel
from hq.platform.application.read_requests import read_request_lifetime

from . import doors, rehearsals
from .names import DRAFTED, PUSHED, backed_up, hexed, iso
from .sweep import amend, read_again

# Each as a source sends it: who, what, about what, how long ago, and the readings it made due.
EVENTS = (
    (InboundSource.WORKER, GITHUB, "push", "example/hq", PUSHED, (REPOSITORY_KIND,)),
    (
        InboundSource.WORKER,
        "cloudflare_api",
        "universal_ssl_event_type",
        "0123abcd",
        timedelta(minutes=9),
        (EDGE_CERTIFICATE_KIND, ALERT_KIND),
    ),
    (InboundSource.WORKER, GITHUB, "pull_request", "example/photo-library", DRAFTED, (REPOSITORY_KIND,)),
    (InboundSource.WORKER, GITHUB, "star", "example/hq", timedelta(hours=7), ()),
    (InboundSource.LOCAL, "pocket_id", "CLIENT_UPDATED", "Phone assistant", timedelta(minutes=2), (POCKET_ID_API,)),
    (InboundSource.LOCAL, "pocket_id", LOGOUT_ARRIVAL, "riley", timedelta(minutes=6), ()),
    (InboundSource.HOST, "host", f"{UNIT_JOB}.done", "severino-hq-backup.service", backed_up(), (UNIT_KIND,)),
    (
        InboundSource.HOST,
        "host",
        f"{DOCKER_CONTAINER}.start",
        "hq",
        rehearsals.ended(rehearsals.RUNNING),
        CONTAINER_CHANGED,
    ),
)


def _delivery(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def delivered() -> list[dict]:
    """GitHub's log of the deliveries among ``EVENTS``, each answered."""

    return [
        {
            "guid": _delivery(number),
            "event": event,
            "action": "",
            "status": "OK",
            "status_code": 200,
            "delivered_at": iso(age),
        }
        for number, (_source, provider, event, _subject, age, _reads) in enumerate(EVENTS, start=1)
        if provider == GITHUB
    ]


def _store(number: int, source, provider: str, event: str, subject: str, age: timedelta, reads) -> None:
    now = timezone.now()
    InboundEvent.objects.create(
        provider=provider,
        event=event,
        subject=subject,
        delivery_id=_delivery(number),
        source=source,
        received_at=now - age,
        applied_at=now - age,
        # A sign-out ends sessions, and makes nothing due to read.
        outcome=InboundOutcome.APPLIED if reads or event == LOGOUT_ARRIVAL else InboundOutcome.IGNORED,
        reads=list(reads),
    )


def told() -> None:
    """Each of ``EVENTS``, stored as the controller's bridge reports it, and
    each channel heard a moment ago, as it says it is listening when nothing happens."""

    with doors.controller("events"):
        for number, each in enumerate(EVENTS, start=1):
            _store(number, *each)
    for source in (InboundSource.WORKER, InboundSource.LOCAL, InboundSource.HOST):
        readings.record(readings.heartbeat(channel(source)), {})


def github_told() -> None:
    """GitHub's events of example/homelab since its read, each standing over
    it as told: a push to main, its weekly scan running again, and a pull
    request opened."""

    repository, url = "example/homelab", "https://github.com/example/homelab"
    pushed, now = hexed("pushed", repository, length=40), timezone.now()
    push = {"ref": "refs/heads/main", "pushed_at": iso(timedelta(minutes=6)), "head.url": f"{url}/commit/{pushed}"}
    said = {**push, "head.message": "Pin the backup image by digest", "head.date": iso(timedelta(minutes=7))}
    inbound_testing.told(repository, "push", pushed, said, at=now - timedelta(minutes=6))
    scan = {"id": "203", "url": f"{url}/actions/runs/203"}
    run = {**scan, "name": "Scan", "event": "schedule", "status": "in_progress"}
    started = {"created_at": iso(timedelta(minutes=5)), "updated_at": iso(timedelta(minutes=4))}
    inbound_testing.told(repository, "workflow_run.in_progress", pushed, run | started, at=now - timedelta(minutes=4))
    pull = {
        "action": "opened",
        "number": "61",
        "title": "Check that each backup restores",
        "url": f"{url}/pull/61",
        "branch": "backup-restore-check",
        "label": "",
        "created_at": iso(timedelta(minutes=2)),
        "updated_at": iso(timedelta(minutes=2)),
    }
    head = hexed("restore", repository, length=40)
    inbound_testing.told(repository, "pull_request.opened", head, pull, at=now - timedelta(minutes=2), asking=True)


def unread() -> None:
    """A push told a moment ago, and a unit's failure told longer ago than
    its ask forces a read, each repository but the push's read since and the
    unit's only tried, by a read that failed: so an event's way stands waiting
    on its read, and one stands not read."""

    lapsed = read_request_lifetime() + timedelta(minutes=1)
    with doors.controller("events"):
        _store(len(EVENTS) + 1, InboundSource.WORKER, GITHUB, "push", "example/hq", timedelta(0), (REPOSITORY_KIND,))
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
    read_again(kind=REPOSITORY_KIND)
    amend(REPOSITORY_KIND, change={"read_at": before.isoformat()}, repository="example/hq")
    failed = {"reachable": False, "error": "The machine's report timed out."}
    ProviderInventory.objects.filter(kind=UNIT_KIND).update(observed_at=before, **failed)
