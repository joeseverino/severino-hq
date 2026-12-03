"""A press that asks the controller for an operation says how that operation
stands wherever it is drawn: waiting, under way, done in the controller's own
words until the reading taken after it is in, or failed with its reason."""

from datetime import timedelta
from itertools import count

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import declare

from .. import cadence
from ..pages import PageAction

KEY = "example-app-container"
KIND = "portainer.container"
State = OperationRequest.State


class PressFollowsItsOperationTests(TestCase):
    def setUp(self):
        self.resource = declare(KEY, KIND, {"connection_ref": "example-portainer", "host": "example-01", "name": "app"})
        self.keys = count()
        # A controller reports to this HQ, so a reading asked for is coming.
        cadence.note_controller()

    def press(self):
        """The Start press a finding's fix is drawn as, from its emitted link."""

        link = {
            "label": "Start",
            "url": f"/infrastructure/{KEY}/start/",
            "method": "POST",
            "capability": "infrastructure.resource.start",
            "target": KEY,
        }
        return PageAction.of(link).asked

    def asked(self, state, **fields):
        return OperationRequest.objects.create(
            resource=self.resource,
            action=OperationRequest.Action.START,
            state=state,
            requested_actor="example-person",
            requested_interface="web",
            idempotency_key=f"example-{next(self.keys)}",
            **fields,
        )

    def ended(self, state, message):
        now = timezone.now()
        return self.asked(
            state,
            claimed_by="example-controller",
            claimed_at=now,
            completed_at=now,
            result={"message": message},
        )

    def test_one_never_pressed_says_nothing(self):
        press = self.press()

        self.assertEqual(press.standing.state, "idle")
        self.assertFalse(press.following)

    def test_waiting_and_under_way_are_followed(self):
        operation = self.asked(State.QUEUED)
        self.assertEqual((self.press().standing.state, self.press().following), ("queued", True))

        OperationRequest.objects.filter(pk=operation.pk).update(
            state=State.CLAIMED,
            claimed_by="example-controller",
            claimed_at=timezone.now(),
            lease_expires_at=timezone.now() + timedelta(minutes=5),
        )
        self.assertEqual((self.press().standing.state, self.press().following), ("running", True))

    def test_done_says_the_controllers_words_until_the_reading_after_it_is_in(self):
        self.ended(State.SUCCEEDED, "app is running.")

        press = self.press()
        self.assertEqual((press.standing.state, press.standing.note), ("done", "app is running."))
        self.assertTrue(press.following)

        ProviderInventory.objects.update_or_create(kind=KIND, defaults={"records": [], "reachable": True})
        read = self.press()
        self.assertEqual(read.standing.state, "idle")
        self.assertFalse(read.following)

    def test_a_failure_says_why_and_is_not_followed(self):
        self.ended(State.FAILED, "Docker refused to start app: port 8080 is in use.")

        press = self.press()
        self.assertEqual(
            (press.standing.state, press.standing.note), ("failed", "Docker refused to start app: port 8080 is in use.")
        )
        self.assertFalse(press.following)
