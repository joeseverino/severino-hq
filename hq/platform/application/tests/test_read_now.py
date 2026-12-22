"""Refresh: an operator asks for one connection, one kind or everything to be read.

The forced kinds are due on the next pull whatever the cadence says, and only
the kinds that connection's credential reads. The request goes through the one
gated capability, POST only.
"""

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase, override_settings

from hq.domains.control_plane.models import ReadRequest
from hq.platform.core.testing import connection

from ..action_links import read_now_payload
from ..capabilities import execute_capability
from ..security import cli_principal

READ_NOW = "infrastructure.controller.refresh"
SWEEPS = override_settings(
    SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=3600,
    SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
)


@SWEEPS
class RefusalTests(TestCase):
    def setUp(self):
        connection("tailscale", "example-tailnet")

    def test_two_subjects_at_once_are_refused(self):
        result = execute_capability(
            READ_NOW,
            {"connection_refs": ["example-tailnet"], "every_connection": True},
            principal=cli_principal(),
        )

        self.assertEqual(result["error"]["code"], "invalid_input")
        self.assertFalse(ReadRequest.objects.exists())


class PayloadTests(SimpleTestCase):
    def test_the_payload_is_the_inverse_of_the_link(self):
        asked = QueryDict("connection_ref=+example-tailnet+&kind=&kind=tailscale.device&kind=tailscale.device")

        self.assertEqual(
            read_now_payload(asked, QueryDict("connection_ref=example-dns")),
            {"connection_refs": ["example-tailnet", "example-dns"], "kinds": ["tailscale.device"]},
        )
        self.assertEqual(read_now_payload(QueryDict("every_connection=1")), {"every_connection": True})
        self.assertEqual(read_now_payload(QueryDict("every_connection=yes")), {})


@SWEEPS
class ForcedKindsTests(TestCase):
    def test_a_page_of_read_now_controls_costs_no_more_queries_for_more_connections(self):
        from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

        from ..projection import projection_scope
        from ..read_requests import forced_kinds

        refs = [f"example-tailnet-{index}" for index in range(5)]

        def arrange(count):
            for ref in refs[:count]:
                connection("tailscale", ref)

        def draw(count):
            with projection_scope():
                return [forced_kinds(ref, "") for ref in refs[:count]]

        assert_cost_does_not_grow(
            self, sizes=(1, len(refs)), arrange=arrange, draw=draw, rows=lambda forced: sum(map(bool, forced))
        )


class UnansweredTests(TestCase):
    def test_a_read_nobody_answers_by_the_end_of_its_wait_stands_failed_with_where_to_look(self):
        from datetime import timedelta

        from django.utils import timezone

        from .. import cadence
        from ..action_links import read_now
        from ..asks import read_now_standing
        from ..read_requests import read_request_lifetime

        connection("tailscale", "example-tailnet")
        cadence.note_controller()
        answer = execute_capability(READ_NOW, {"connection_refs": ["example-tailnet"]}, principal=cli_principal())
        self.assertTrue(answer["ok"], answer)
        url = read_now(cadence.ControllerSweepCommand(connection_refs=("example-tailnet",))).reach[0]
        waiting = read_now_standing(url)
        self.assertTrue(waiting.live)
        self.assertIsNotNone(waiting.until)

        ReadRequest.objects.update(requested_at=timezone.now() - read_request_lifetime() - timedelta(minutes=1))
        ended = read_now_standing(url)
        self.assertEqual(ended.state, "failed")
        self.assertTrue(ended.url)
