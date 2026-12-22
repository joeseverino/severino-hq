"""Every kind of sweep verdict, walked by both sides of the bridge.

The golden file holds the verdict HQ derives for each arrangement below, as
the controller is sent it. The controller walks the same file
(``controller/runtime/sweep_golden_test.go``) and does what each says, so a
meaning the two sides read differently fails one of them.
"""

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.test import TestCase, override_settings, tag
from django.utils import timezone

from hq.domains.control_plane.models import ReadRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import channel_heard, connection

from .. import readings
from ..derivation_testing import frozen
from ..inventory_testing import store, whole_sweep
from ..sweep_verdict import sweep_due

GOLDEN = Path(settings.BASE_DIR) / "controller/runtime/testdata/golden/verdicts.json"
CONTROLLER = "example-controller"
HOUR = timedelta(hours=1)
SOURCE = "https://github.com/example/hq"


def _ask(**subject: str) -> None:
    ReadRequest.objects.create(requested_at=timezone.now(), **subject)


def _release_ended_since_the_worker_was_read() -> None:
    """HQ's live release, whose run, which deploys the events Worker as its
    last job, ended after the Worker was last read."""

    ended = (timezone.now() - timedelta(minutes=2)).isoformat()
    run = {"connection_ref": "github", "repository": "example/hq", "url": f"{SOURCE}/actions/runs/9"}
    release = {"environment": "production", "sha": "a" * 40, "state": "success", "outcome": "live"}
    store(
        "github.repository",
        {
            **run,
            "url": SOURCE,
            "default_branch": "main",
            "deployments": [{**release, "url": run["url"], "ended_at": ended}],
        },
    )
    store(
        "github.workflow_run",
        {**run, "name": "Deploy", "branch": "main", "id": 9, "status": "completed", "updated_at": ended},
    )
    store("cloudflare.worker", {"connection_ref": "example-cloudflare", "name": "hq-events"}, age=timedelta(minutes=5))


# Each arrangement on an estate every sweep read a moment ago, with one SSH
# connection that failed its last probe and one that answered.
ARRANGEMENTS: dict[str, Callable[[], None]] = {
    "nothing swept yet": lambda: ProviderInventory.objects.all().delete(),
    "due on the sweep's clock": lambda: whole_sweep(age=2 * HOUR),
    "not due": lambda: None,
    "a kind never read": lambda: ProviderInventory.objects.filter(kind="npm.proxy_host").delete(),
    "one kind due alone": lambda: store("adguard.rewrite", age=HOUR),
    "a kind nearly due joins the whole sweep": lambda: (
        whole_sweep(age=timedelta(minutes=45)),
        store("adguard.rewrite", age=HOUR),
    ),
    "the analytics step due alone": lambda: (
        readings.record("sweep-step.connections", {}),
        readings.record("sweep-step.analytics", {}, observed_at=timezone.now() - HOUR),
    ),
    "a kind events keep current": lambda: (
        whole_sweep(age=2 * HOUR),
        channel_heard(),
        store("github.repository", age=HOUR / 2),
        readings.record("sweep-whole.github.repository", {}, observed_at=timezone.now() - HOUR / 2),
    ),
    "asked for a kind": lambda: _ask(kind="adguard.rewrite"),
    "asked for one repository": lambda: _ask(kind="github.repository", subject="example/app"),
    "asked for a connection": lambda: _ask(connection_ref="example-down"),
    "asked for everything": _ask,
    "asked for one repository of a sweep due on its clock": lambda: (
        whole_sweep(age=2 * HOUR),
        _ask(kind="github.repository", subject="example/app"),
    ),
    "asked for one repository of a kind due alone": lambda: (
        store("github.repository", age=HOUR),
        _ask(kind="github.repository", subject="example/app"),
    ),
    "the release's run ended since the events Worker was read": _release_ended_since_the_worker_was_read,
}


@tag("source")
# One interval whether HQ is in use or not, so no arrangement reads the Mac's.
@override_settings(
    SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=3600,
    SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=3600,
    SEVERINO_SSH_PROBE_INTERVAL_SECONDS=3600,
    SEVERINO_HQ_SOURCE=SOURCE,
)
class SweepVerdictsGoldenTests(TestCase):
    def setUp(self):
        self.enterContext(frozen())

    def test_the_golden_file_is_the_verdict_hq_derives_for_each_arrangement(self):
        derived = {}
        for name, arrange in ARRANGEMENTS.items():
            with transaction.atomic():
                whole_sweep()
                for ref, reachable in (("example-down", False), ("example-up", True)):
                    connection("ssh", ref, reachable=reachable, observed_at=timezone.now() - timedelta(minutes=5))
                arrange()
                derived[name] = json.loads(json.dumps(sweep_due(CONTROLLER)))
                transaction.set_rollback(True)
        written = json.dumps(derived, indent=2) + "\n"
        self.assertEqual(
            json.loads(GOLDEN.read_text(encoding="utf-8")),
            derived,
            f"rewrite {GOLDEN.relative_to(settings.BASE_DIR)} with what HQ derives, and the controller "
            f"walks it:\n{written}",
        )
