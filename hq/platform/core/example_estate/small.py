"""A small install: one machine at home, a DNS server, Caddy and single
sign-on, and none of the other tools HQ reads.

Set up and running, so what HQ says there is what it says of a tool that is
not here. Caddy, on the machine HQ runs on, is read and declared nowhere.
"""

from functools import partial

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.providers import STORED_KINDS, record_spec
from hq.platform.application import cadence, inventory_testing, page_reads
from hq.platform.application.report_testing import report_connections
from hq.platform.core.network import SOCKET_PEER

from . import history
from .infra import answering, observe
from .names import ADGUARD, HQ, LAN, stamp

MACHINE = "home-server"
READER = "10.100.200.50"
# Each name the DNS server points at the machine, and where its Caddy forwards it.
SITES = {HQ: "localhost:8000", "photos.example.com": "localhost:2283", "recipes.example.com": "localhost:9925"}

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
                {"connection_ref": MACHINE, "domain": name, "upstream": upstream, "to_requested_host": False}
                for name, upstream in SITES.items()
            ),
        )
        observe(ManagedResource.objects.all())
    history.settle()


def _swept() -> None:
    """One sweep of each kind, those nothing here can read reported so."""

    held = {ADGUARD, "ssh"}
    host = {"host.filesystem", "host.reboot", "host.unit"}
    for kind in filter(cadence.every_sweep, STORED_KINDS):
        store(kind, connected=kind in host or not held.isdisjoint(page_reads.readers([kind])))
    # No sign-in names a GitHub account, so the controller has no profile to read.
    store("github.profile", connected=False)
    store("host.filesystem", {"mount": "/", "free_bytes": 40 * 2**30, "total_bytes": 100 * 2**30, "read_at": stamp()})
