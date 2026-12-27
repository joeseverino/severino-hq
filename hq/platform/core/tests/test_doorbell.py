"""The keeper asks whether a pass is due as a write it reads commits, whoever
wrote it, and as a pass comes due with time alone, so the request that wrote
pays for none of the asking and work queued anywhere starts its pass at once."""

import threading
from datetime import timedelta
from unittest import mock

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.tests.test_moved_settings_apply import REWRITE, _Estate
from hq.platform.application import cadence
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.inventory_testing import whole_sweep
from hq.platform.application.security import cli_principal
from hq.platform.core import ahead
from hq.platform.core.duties import Duty
from hq.platform.core.testing import declare
from hq.platform.core.unix_server import ANSWERING

# A bound on a wait for the other thread, never a pause: a ring that is coming
# arrives long before it.
ARRIVES_WITHIN = 30.0


class AWriteAsksOffTheRequestThreadTests(_Estate):
    def test_a_capability_write_runs_none_of_pass_dues_queries(self):
        asked_here: list[dict] = []
        real = cadence.pass_due

        def pass_due():
            with CaptureQueriesContext(connection) as queries:
                answer = real()
            asked_here.extend(queries.captured_queries)
            return answer

        # A keeper that settles the ask, whose thread would read this test's
        # rows on a connection that cannot see them; that it is asked is the
        # promise here.
        woken = mock.Mock()
        with (
            mock.patch.object(cadence, "pass_due", pass_due),
            mock.patch.object(cadence.RINGS, "wakes", woken),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = execute_capability(
                "infrastructure.resource.create",
                {"key": "example-rewrite", "kind": "adguard.rewrite", "spec": dict(REWRITE)},
                principal=cli_principal(),
            )
        self.addCleanup(cadence.RINGS._asked.clear)

        self.assertTrue(result["ok"], result)
        self.assertEqual(asked_here, [])
        self.assertTrue(woken.called)
        self.assertTrue(cadence.RINGS.asked)

    def test_capabilities_that_commit_together_ask_once_where_no_keeper_runs(self):
        # As a seed or a management command runs many in one transaction:
        # each would otherwise ask pass_due, which reads the whole estate.
        with (
            mock.patch.object(cadence, "pass_due", return_value="") as asked,
            self.captureOnCommitCallbacks(execute=True),
            transaction.atomic(),
        ):
            for index in range(3):
                result = execute_capability(
                    "infrastructure.resource.create",
                    {
                        "key": f"example-rewrite-{index}",
                        "kind": "adguard.rewrite",
                        "spec": {**REWRITE, "domain": f"app{index}.example.com"},
                    },
                    principal=cli_principal(),
                )
                self.assertTrue(result["ok"], result)

        self.assertEqual(asked.call_count, 1)


class AnyWriterRingsTests(TransactionTestCase):
    def setUp(self):
        # Read a minute ago: no sweep is due, so only what the test does rings.
        whole_sweep(age=timedelta(minutes=1))
        self.rung = threading.Event()
        self.enterContext(mock.patch.object(cadence, "_ring", side_effect=lambda _doorbell: self.rung.set() or True))

    def test_work_queued_by_a_writer_that_is_no_capability_rings_at_once(self):
        spec = {"domain": "app.example.com", "answer": "192.0.2.1"}
        resource = declare("example-rewrite", "adguard.rewrite", spec, observed_generation=1)
        with ahead.keeping((cadence.RINGS,)):
            self.assertFalse(self.rung.is_set())
            # As a bridge report queues a follow-on: written, with no capability around it.
            OperationRequest.objects.create(
                resource=resource, action=OperationRequest.Action.RECONCILE, idempotency_key="example-follow-on"
            )
            self.assertTrue(self.rung.wait(ARRIVES_WITHIN), "Work queued outside a capability did not ring.")

    def test_a_web_started_beside_another_rings_only_once_it_answers_for_hq(self):
        ANSWERING.wait()
        self.addCleanup(ANSWERING.begin)
        with (
            mock.patch.object(cadence, "pass_due", return_value="A sweep is due."),
            ahead.keeping((Duty(("control_plane.OperationRequest",), cadence.ring_when_due),)),
        ):
            self.assertEqual(ahead.KEEPER.duties, ())
            ANSWERING.begin()
            self.assertTrue(self.rung.wait(ARRIVES_WITHIN), "A pass that was due as it started did not ring.")

    def test_a_pass_that_comes_due_with_time_alone_rings_at_its_moment(self):
        # Due a moment after the keeper first asks, with nothing written since.
        asks = iter(("", "A sweep is due."))
        with (
            mock.patch.object(cadence, "pass_due", side_effect=lambda: next(asks, "")),
            mock.patch.object(cadence, "next_due", side_effect=lambda: timezone.now() + timedelta(seconds=0.1)),
            ahead.keeping((cadence.RINGS,)),
        ):
            self.assertTrue(self.rung.wait(ARRIVES_WITHIN), "A pass that came due with time alone did not ring.")
