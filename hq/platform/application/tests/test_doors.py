from django.test import SimpleTestCase

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.jobs.runner import SCHEDULER

from ..doors import Attribution
from ..security import CONTROLLER_INTERFACE, INTERNAL_INTERFACE, JOB_INTERFACE, internal_principal


class MachineryTests(SimpleTestCase):
    def test_hqs_own_machinery_reads_alike_through_its_door_and_inside_hq(self):
        """The principal HQ's own work binds names it as its own door does."""

        for actor, door in ((CONTROLLER, CONTROLLER_INTERFACE), (SCHEDULER, JOB_INTERFACE)):
            inside = internal_principal(actor)
            with self.subTest(actor):
                self.assertEqual(inside.interface, INTERNAL_INTERFACE)
                self.assertEqual(Attribution(inside.actor, inside.interface).asker, Attribution(actor, door).asker)
