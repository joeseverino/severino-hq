"""Every kind of sweep verdict, walked by both sides of the bridge.

The golden file holds the verdict HQ derives for each arrangement below, as
the controller is sent it. The controller walks the same file
(``controller/runtime/sweep_golden_test.go``) and does what each says, so a
meaning the two sides read differently fails one of them.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.test import TestCase, override_settings, tag
from django.utils import timezone

from hq.platform.core.testing import connection

from .. import cadence, reading_due, sweep_verdict
from ..derivation_testing import frozen
from ..inventory_testing import store, whole_sweep

GOLDEN = Path(settings.BASE_DIR) / "controller/runtime/testdata/golden/verdicts.json"
CONTROLLER = "example-controller"
# What the verdicts say of when a release ended is the same on every run.
NOW = datetime(2026, 3, 2, 9, tzinfo=UTC)
HOUR = timedelta(hours=1)
SOURCE = "https://github.com/example/hq"
PROBED = [
    {"connection_ref": ref, "ok": ok, "probed": True} for ref, ok in (("example-down", False), ("example-up", True))
]


def _release_ended_since_the_worker_was_read() -> None:
    """HQ's live release, whose run, which deploys the events Worker as its
    last job, ended after the Worker was last read."""

    whole_sweep(cloudflare_worker=timedelta(minutes=5))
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
    sweep_verdict.ask_for_release()


# Each arrangement on an estate every sweep read a moment ago, with one SSH
# connection that failed its last probe and one that answered.
ARRANGEMENTS: dict[str, Callable[[], object]] = {
    "nothing swept yet": lambda: (
        reading_due.declare({}),
        reading_due.declare(sweep_verdict.clocks()),
    ),
    "not due": lambda: None,
    "one kind due alone": lambda: whole_sweep(adguard_rewrite=HOUR),
    "asked for a kind": lambda: cadence.ask(reads=("adguard.rewrite",)),
    "asked for one repository": lambda: cadence.ask(reads=("github.repository",), subject="example/app"),
    "asked for a connection": lambda: cadence.ask(connections=("example-down",)),
    "one kind due brings each nearly due, beside a repository asked for": lambda: (
        whole_sweep(age=timedelta(minutes=45), adguard_rewrite=HOUR),
        reading_due.sync("github.repository", ["example/app"]),
        cadence.ask(reads=("github.repository",), subject="example/app"),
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
        self.clock = self.enterContext(frozen(NOW))

    def test_the_golden_file_is_the_verdict_hq_derives_for_each_arrangement(self):
        derived = {}
        for name, arrange in ARRANGEMENTS.items():
            with transaction.atomic():
                whole_sweep()
                for ref, reachable in (("example-down", False), ("example-up", True)):
                    connection("ssh", ref, reachable=reachable, observed_at=timezone.now() - timedelta(minutes=5))
                sweep_verdict.probed(PROBED, timezone.now())
                reading_due.sync("github.repository", ["example/app"])
                reading_due.stored(reading_due.take("github.repository", HOUR, 9, timezone.now()), ["example/app"])
                arrange()
                self.clock.shift(timedelta(seconds=1))
                derived[name] = json.loads(json.dumps(sweep_verdict.begin(CONTROLLER)))
                transaction.set_rollback(True)
        written = json.dumps(derived, indent=2) + "\n"
        self.assertEqual(
            json.loads(GOLDEN.read_text(encoding="utf-8")),
            derived,
            f"rewrite {GOLDEN.relative_to(settings.BASE_DIR)} with what HQ derives, and the controller "
            f"walks it:\n{written}",
        )
