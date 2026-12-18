from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from hq.domains.control_plane.models import Filing, OperationRequest
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import person

from ..automation_runs import capability_name, operation_registry
from ..projection import projection_scope
from ..restart_flow import RESTART
from ..security import web_principal


class RestartTests(TestCase):
    def test_a_reader_who_sees_no_machine_is_offered_no_restart(self):
        with throwaway_media(), seeds.built("restart-ready") as owner:
            schedule = next(each for each in operation_registry().values() if "reboot-pending" in each.fixes)
            name = capability_name(schedule.id)
            with projection_scope():
                self.assertTrue(RESTART.offers(name, web_principal(owner)))
            with projection_scope():
                self.assertEqual(dict(RESTART.offers(name, web_principal(person()))), {})

    def test_reading_the_restarts_costs_the_same_however_many_ended_before(self):
        def cost() -> int:
            with projection_scope(), CaptureQueriesContext(connection) as queries:
                restarts = RESTART.now()
                for key, restart in restarts.items():
                    RESTART.of(restart, key)
            # One machine is one restart: the ones it ended before go with them.
            self.assertEqual(len(restarts), 1)
            return len(queries)

        with throwaway_media(), seeds.built("restart-verified"):
            run = OperationRequest.objects.filter(filings__sequence=RESTART.name).first()
            once = cost()
            for day in range(1, 21):
                Filing.objects.create(
                    operation=run, sequence=RESTART.name, key=f"machine:docker-host-01@2026-11-{day:02}T03:00:00Z"
                )
            self.assertEqual(cost(), once)
