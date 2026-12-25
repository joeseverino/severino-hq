"""What HQ is asked to read: a page asks for its own readings, only those and
only when due, and an operator for one connection, one kind or everything."""

from datetime import timedelta
from unittest.mock import patch

from django.http import QueryDict
from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.inventory_testing import asked_kinds, nothing_asked
from hq.platform.core.testing import connection, declare

from .. import visit_refresh
from ..action_links import read_now, read_now_payload
from ..asks import Standing, read_now_standing
from ..cadence import ControllerSweepCommand
from ..cadence_testing import controller_arrived, controller_never_arrived
from ..capabilities import execute_capability
from ..read_requests import read_request_lifetime
from ..record_errors import RecordNotFound
from ..security import cli_principal
from ..visit_refresh import Reads, VisitRefreshCommand, request_visit_refresh

SWEEPS = override_settings(
    SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS=3600,
    SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS=43200,
)
OLD = timedelta(hours=3)
# A kind whose reader calls a provider's API.
FAST = "adguard.rewrite"


def store(kind: str, *, age: timedelta = timedelta(0), attempted: timedelta | None = None) -> None:
    """A stored reading ``age`` old, last attempted ``attempted`` ago (its age by default)."""

    row, _created = ProviderInventory.objects.update_or_create(
        kind=kind, defaults={"records": [], "reachable": True, "observed_at": timezone.now() - age}
    )
    ProviderInventory.objects.filter(pk=row.pk).update(
        read_at=timezone.now() - (age if attempted is None else attempted)
    )


def page(*kinds: str):
    """One page, ``example``, assembled from ``kinds``."""

    return patch.dict(
        visit_refresh.SUBJECTS,
        {"example": lambda name: Reads(kinds) if name == "known" else None},
    )


# What a page is told when nothing is being read for it.
NOTHING_ASKED = {"ok": True, "standing": Standing().as_json(), "message": "", "requested": []}


@SWEEPS
class VisitRefreshTests(TestCase):
    def setUp(self):
        # A controller that arrived a moment ago.
        controller_arrived()
        nothing_asked()

    def ask(self, name: str = "known"):
        return request_visit_refresh(VisitRefreshCommand("example", name))

    def test_a_page_hq_does_not_have_or_no_controller_will_read_for_asks_for_nothing(self):
        store(FAST, age=OLD)
        with page(FAST):
            for subject, name in (("example", "unknown"), ("no-such-subject", "known"), ("machine", "no-such-machine")):
                with self.subTest(subject=subject), self.assertRaises(RecordNotFound):
                    request_visit_refresh(VisitRefreshCommand(subject, name))

            controller_never_arrived()
            self.assertEqual(self.ask(), NOTHING_ASKED)
        self.assertEqual(set(asked_kinds()), set())

    def test_a_waiting_read_says_what_waits_and_says_so_when_no_controller_will_take_it(self):
        store(FAST, age=OLD)
        with page(FAST):
            self.ask()
            self.assertEqual(visit_refresh.visit_standing("example", "known").state, "queued")

            controller_arrived(ago=timedelta(hours=2))
            stalled = visit_refresh.visit_standing("example", "known")

        self.assertFalse(stalled.live)
        self.assertEqual(stalled.state, "failed")


class SubjectTests(TestCase):
    """What a real page is assembled from, looked up rather than told."""

    def test_a_service_is_read_through_the_kinds_its_declarations_are(self):
        declare("example-rewrite", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

        self.assertEqual(visit_refresh.reads_of("service", "app.example.test").kinds, ("adguard.rewrite",))


READ_NOW = "infrastructure.controller.refresh"


@SWEEPS
class ReadNowTests(TestCase):
    def read_now(self, **asked):
        return execute_capability(READ_NOW, asked, principal=cli_principal())

    def test_a_link_s_query_is_the_read_it_asks_for_and_two_subjects_at_once_are_refused(self):
        kinds = QueryDict("connection_ref=+example-tailnet+&kind=&kind=tailscale.device&kind=tailscale.device")
        self.assertEqual(
            read_now_payload(kinds, QueryDict("connection_ref=example-dns")),
            {"connection_refs": ["example-tailnet", "example-dns"], "kinds": ["tailscale.device"]},
        )
        self.assertEqual(read_now_payload(QueryDict("every_connection=1")), {"every_connection": True})
        self.assertEqual(read_now_payload(QueryDict("every_connection=yes")), {})

        connection("tailscale", "example-tailnet")
        result = self.read_now(connection_refs=["example-tailnet"], every_connection=True)
        self.assertEqual((result["error"]["code"], set(asked_kinds())), ("invalid_input", set()))

    def test_a_read_nobody_answers_by_the_end_of_its_wait_stands_failed_with_where_to_look(self):
        connection("tailscale", "example-tailnet")
        controller_arrived()
        self.assertTrue(self.read_now(connection_refs=["example-tailnet"])["ok"])
        url = read_now(ControllerSweepCommand(connection_refs=("example-tailnet",))).reach[0]
        waiting = read_now_standing(url)
        self.assertTrue(waiting.live and waiting.until)

        with frozen(timezone.now() + read_request_lifetime() + timedelta(minutes=1)):
            ended = read_now_standing(url)
        self.assertEqual((ended.state, bool(ended.url)), ("failed", True))
