"""Each bridge socket serves only its own lane: the automation worker's
leases and ends the automation kinds' work, through its claim, renewal and
report alone, the controller's every other kind's, and the event readers'
takes events alone. All run as one account and name one host, so the socket
is all that tells them apart."""

from datetime import timedelta
from typing import Any

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.bridge_actions import (
    ACTIONS,
    AUTOMATION_KINDS,
    DECLARED,
    EVENTS_ACTIONS,
    WORKER_ACTIONS,
)
from hq.domains.control_plane.connection_shapes import READ_PROFILE
from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.providers import PROVIDERS, STORED_KINDS
from hq.platform.application.cadence import automation_standing
from hq.platform.core.testing import declare

from . import bridge_client

CONTROLLER, WORKER, EVENTS = bridge_client.application, bridge_client.worker(), bridge_client.events()


def held() -> dict[str, Any]:
    """The members of work the one host holds: both sides name themselves for it, so the name decides nothing."""

    now = timezone.now()
    lease = {"claimed_at": now, "lease_expires_at": now + timedelta(minutes=5)}
    return {"state": OperationRequest.State.CLAIMED, "claimed_by": "example-host", **lease}


def queued(kind: str, action: str, **members: Any) -> OperationRequest:
    named = f"example-{kind.replace('.', '-')}-{action}"
    return OperationRequest.objects.create(
        resource=declare(named, kind), action=action, idempotency_key=named, input={"generation": 1}, **members
    )


class LaneTests(TestCase):
    def test_a_socket_serves_its_own_actions_alone(self):
        for app, served in ((CONTROLLER, ACTIONS), (WORKER, WORKER_ACTIONS), (EVENTS, EVENTS_ACTIONS)):
            for action in sorted(set(DECLARED) - {each.name for each in served}):
                with self.subTest(served=served[0].name, action=action):
                    self.assertEqual(bridge_client.request(f"/{action}", app=app).status, 404)
        self.assertEqual({action.name for action in WORKER_ACTIONS}, {"claim", "renew", "report", "waiting"})
        self.assertEqual({action.name for action in EVENTS_ACTIONS}, {"events"})

    def test_work_is_claimed_renewed_and_ended_on_its_own_socket_alone(self):
        for kind in sorted(set(PROVIDERS) | AUTOMATION_KINDS):
            own, other = (WORKER, CONTROLLER) if kind in AUTOMATION_KINDS else (CONTROLLER, WORKER)
            work = queued(kind, "reconcile", **held())
            query = {"controller-id": "example-host"}
            on_it = {**query, "operation": str(work.pk)}
            report = b'{"success":true,"observed_generation":1}'
            with self.subTest(kind=kind):
                for path, asked, body in (
                    ("/claim", {**query, "capability": f"{kind}:reconcile"}, b""),
                    ("/renew", on_it, b"{}"),
                    ("/report", on_it, report),
                ):
                    self.assertEqual(bridge_client.request(path, query=asked, body=body, app=other).status, 400, path)
                kept = OperationRequest.objects.get(pk=work.pk)
                self.assertEqual((kept.state, kept.lease_expires_at), (work.state, work.lease_expires_at))
                self.assertEqual(bridge_client.request("/renew", query=on_it, body=b"{}", app=own).status, 200)
        self.assertLessEqual(AUTOMATION_KINDS, set(STORED_KINDS))

    def test_the_hosts_ask_names_only_the_workers_a_claim_would_give_work(self):
        profiles = [READ_PROFILE, "example.change"]

        def waiting() -> list[str]:
            return bridge_client.call("waiting", app=WORKER, profile=profiles)["profiles"]

        # Work of another lane, or one claimed already, is no worker's to start for.
        queued("tls.certificate", "reconcile")
        queued("automation.operation", "run", **held())
        self.assertEqual(waiting(), [])
        for profile in profiles:
            self.assertIsNotNone(automation_standing(profile).seen_at, profile)

        queued("automation.source", "scan")
        self.assertEqual(waiting(), [READ_PROFILE])
