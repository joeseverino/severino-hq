"""A small install: one machine at home, a DNS server, Caddy and single
sign-on, and none of the other tools HQ reads.

Set up and running, so what HQ says there is what it says of a tool that is
not here. Caddy, on the machine HQ runs on, is read and declared nowhere, and
takes its sites from the home's own Forgejo. It asked each of them itself, since
nothing else watches one, and renews their certificates, one of which it is
late with. HQ's backup is still to be set up.
"""

from datetime import timedelta
from functools import partial

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.forgejo import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import UNIT_KIND
from hq.domains.control_plane.providers import STORED_KINDS, record_spec
from hq.platform.application import cadence, inventory_testing, page_reads, readings
from hq.platform.application.report_testing import report_connections
from hq.platform.core.network import SOCKET_PEER

from . import agents, history
from .infra import answering, observe
from .names import ADGUARD, FORGEJO, HQ, LAN, SERVERS, SERVERS_URL, hexed, stamp

MACHINE = "home-server"
READER = "10.100.200.50"
# Each name the DNS server points at the machine, and where its Caddy forwards it.
SITES = {HQ: "localhost:8000", "photos.example.com": "localhost:2283", "recipes.example.com": "localhost:9925"}
LATE = "photos.example.com"
# What its Pocket ID lists: an agent granted before it ever called, and an app HQ grants nothing.
HELPER = "night-helper"
CLIENTS = {HELPER: "Night helper", "forgejo": "Forgejo"}
# What its operator noted of a site as they published it.
NOTES = {"recipes.example.com": "The family cookbook"}

# A reader's browser on the private network, forwarded by Caddy beside HQ.
REQUEST = frozendict(
    {
        "HTTP_HOST": HQ,
        "REMOTE_ADDR": READER,
        SOCKET_PEER: "127.0.0.1",
        "HTTP_X_FORWARDED_FOR": READER,
        "HTTP_X_FORWARDED_PROTO": "https",
    }
)

store = partial(inventory_testing.store, controller_id=MACHINE)


def seed(owner):
    """Every record of the install, written into an empty database for ``owner``."""

    with history.dated(owner):
        cadence.note_controller()
        report_connections(
            [
                answering(ADGUARD, "adguard", f"http://{LAN}:3080", f"{len(SITES)} rewrites."),
                answering(MACHINE, "ssh", f"{MACHINE}:22", "Host key matches.", [MACHINE]),
                answering(FORGEJO, "forgejo", "https://git.example.com", "1 repository."),
            ],
            controller_id=MACHINE,
        )
        _swept()
        ManagedResource.objects.create(
            key=MACHINE, kind="machine", spec={"name": MACHINE, "role": "Home server", "addresses": [LAN]}
        )
        rewrites = [{"connection_ref": ADGUARD, "domain": name, "answer": LAN} for name in SITES]
        for rewrite in rewrites:
            ManagedResource.objects.create(
                key=f"{rewrite['domain'].split('.')[0]}-dns",
                kind="adguard.rewrite",
                spec=record_spec("adguard.rewrite", RewriteRecord.model_validate(rewrite)),
            )
        store("adguard.rewrite", *rewrites)
        store(
            "caddy.route",
            *(
                {
                    "connection_ref": MACHINE,
                    "domain": name,
                    "upstream": upstream,
                    "to_requested_host": False,
                    "certificate": _certificate(name),
                }
                for name, upstream in SITES.items()
            ),
        )
        _served_from_git()
        observe(ManagedResource.objects.all())
        _signs_in(owner)
    history.settle()


def _certificate(name):
    """The one Caddy issued for ``name`` from its own authority, valid for half a day."""

    ends = timezone.now() + (timedelta(hours=-1) if name == LATE else timedelta(hours=9))
    return {
        "name": name,
        "provider": "Caddy Local Authority - ECC Intermediate",
        "not_before": (ends - timedelta(hours=12)).isoformat(),
        "expires_on": ends.isoformat(),
        "domains": [name],
    }


def _served_from_git() -> None:
    """The machine's Caddy folder in the home's own Forgejo, loaded, and each site as it then answered."""

    files = {name: hexed(name, MACHINE, length=40) for name in ("caddyfile", "sites")}
    sites = [
        {"name": name, "snippet": "app", "upstream": upstream.rpartition(":")[2], "note": NOTES.get(name, "")}
        for name, upstream in SITES.items()
    ]
    store(
        REPOSITORY_KIND,
        {
            "connection_ref": FORGEJO,
            "repository": SERVERS,
            "url": SERVERS_URL,
            "default_branch": "main",
            "head": {"sha": hexed("head", SERVERS, length=40)},
            "caddy_folders": [
                {
                    "server": MACHINE,
                    "files": files,
                    "snippets": ["app"],
                    "certificates": {},
                    "sites": sites,
                    "fault": None,
                }
            ],
            "read_at": stamp(),
        },
    )
    store(SERVER_KIND, {"connection_ref": MACHINE, "running": True, "installed": files})
    asked = timezone.now() - timedelta(minutes=17)
    answered = {"at": asked.isoformat(), "sites": [{"name": name, "answers": True} for name in SITES]}
    readings.record(f"{readings.SITES_ANSWERED}{MACHINE}", answered, observed_at=asked)


def _signs_in(owner) -> None:
    """HQ's API declared in Pocket ID by the first grant pressed, as the apply after it read it."""

    agents.grant(owner, HELPER, {"delegated": True})
    agents.pocket_id_manager("registered")
    api = ManagedResource.objects.get(key=agents.API_RECORD)
    api.status["names"] = CLIENTS
    api.save(update_fields=["status"])


def _swept() -> None:
    """One sweep of each kind, those nothing here can read reported so."""

    held = {ADGUARD, "ssh"}
    host = {"host.filesystem", "host.reboot", UNIT_KIND}
    for kind in filter(cadence.every_sweep, STORED_KINDS):
        store(kind, connected=kind in host or not held.isdisjoint(page_reads.readers([kind])))
    # No sign-in names a GitHub account, so the controller has no profile to read.
    store("github.profile", connected=False)
    store("host.filesystem", {"mount": "/", "free_bytes": 40 * 2**30, "total_bytes": 100 * 2**30, "read_at": stamp()})
    # The backup's timer elapsed, and its unit was skipped for want of its settings.
    backup = {"unit": "severino-hq-backup.service", "title": "Severino HQ backup", "active": "inactive", "sub": "dead"}
    skipped = {"load": "loaded", "condition": "no", "condition_at": stamp(timedelta(hours=8)), "read_at": stamp()}
    store(UNIT_KIND, {**backup, **skipped})
