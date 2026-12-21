from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.domains.control_plane.models import Filing, OperationRequest
from hq.platform.core.testing import managing_everything, operator, person

from ..automation_runs import capability_name
from ..capabilities import run_capability
from ..inventory_testing import store
from ..machines import Machine
from ..projection import projection_scope
from ..restart_flow import RESTART
from ..security import web_principal
from .procedures import Supply
from .test_containers import inventory, running
from .test_workflows import BACK, MACHINE, NODE, SCHEDULE, SINCE, _stamp


class RestartTests(TestCase):
    """The restart one machine waits on, read as its sweep reports it."""

    def setUp(self):
        super().setUp()
        managing_everything()
        self.operator = web_principal(operator())
        supply = Supply(self, SCHEDULE, BACK)
        supply.know(Machine(MACHINE))
        # A container on it puts the machine on HQ's map.
        inventory("portainer.container", [running("app", "example/app:1.0", host=MACHINE)])
        store(
            "host.reboot", {"pending": True, "since": SINCE, "read_at": _stamp(timezone.now())}, controller_id=MACHINE
        )

    def test_a_reader_who_sees_no_machine_is_offered_no_restart(self):
        name = capability_name(SCHEDULE.id)
        with projection_scope():
            self.assertEqual(set(RESTART.offers(name, self.operator)), {f"{NODE}@{SINCE}"})
            self.assertEqual(dict(RESTART.offers(name, web_principal(person()))), {})

    def test_reading_the_restarts_costs_the_same_however_many_ended_before(self):
        def cost() -> int:
            with projection_scope(), CaptureQueriesContext(connection) as queries:
                restarts = RESTART.now()
                for key, restart in restarts.items():
                    RESTART.of(restart, key)
            # One machine is one restart: the ones it ended before go with them.
            self.assertEqual(set(restarts), {f"{NODE}@{SINCE}"})
            return len(queries)

        payload = {"hosts": [MACHINE], "parameters": {"restart_schedule_at": "03:00"}}
        name = capability_name(SCHEDULE.id)
        asked = run_capability(name, payload, principal=self.operator, idempotency_key="example-1").answer
        # The machine started since, so its restart ended.
        now = timezone.now()
        store("host.reboot", {"pending": False, "read_at": _stamp(now)}, controller_id=MACHINE)
        store("host.boot", {"machine": MACHINE, "read_at": _stamp(now), "uptime_seconds": 60, "came_back": True})
        run = OperationRequest.objects.get(pk=asked["operation"]["id"], filings__sequence=RESTART.name)
        once = cost()
        Filing.objects.bulk_create(
            Filing(operation=run, sequence=RESTART.name, key=f"{NODE}@2025-12-{day:02}T03:00:00Z")
            for day in range(1, 21)
        )
        self.assertEqual(cost(), once)
