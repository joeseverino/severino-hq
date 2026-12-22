"""An event HQ is told of makes the readings its provider declares due, once
per delivery, and makes nothing due that no declaration names."""

import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.models import ReadRequest
from hq.domains.control_plane.observations.portainer import ENVIRONMENT_KIND
from hq.domains.control_plane.provider_adapters.github import INBOUND, PROVIDER
from hq.domains.control_plane.tests import bridge_client

# As the Worker forwards a GitHub delivery: the X-GitHub-Event header, and the
# X-GitHub-Delivery GUID GitHub's docs show.
PUSH = {
    "provider": "github_app",
    "event": "push",
    "subject": "example/app",
    "delivery_id": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
    "received_at": "2026-01-15T12:00:00Z",
}

# As severino-hq-events.service tells of one Docker event: the
# container's name, and Docker's own id, time and action as the delivery.
DIED = {
    "provider": "host",
    "event": "docker.container.die",
    "subject": "example-app",
    "delivery_id": "ede54ee1afda366ab42f824e8a5ffd195155d853ceaec74a927f249ea270c743-1461943101381709551-die",
    "received_at": "2016-04-29T15:18:21.381709Z",
}


PUSHED = sorted(INBOUND[PROVIDER].events["push"])


def worker(*events: dict) -> dict:
    return {"source": "worker", "events": list(events)}


def local(*events: dict) -> dict:
    """As the listener on the Worker on HQ's own host posts them."""

    return {"source": "local", "events": list(events)}


def asked() -> list[str]:
    return sorted(ReadRequest.objects.values_list("kind", flat=True))


class ApplyEventsTests(TestCase):
    def apply(self, batch: dict) -> dict:
        from .. import cadence
        from ..report_testing import bridged

        with (
            mock.patch.object(cadence, "_ring", return_value=True) as self.ring,
            self.captureOnCommitCallbacks(execute=True),
        ):
            return bridged("events", batch)

    def test_a_declared_event_is_stored_once_and_makes_its_reading_due(self):
        from hq.domains.control_plane.models import InboundEvent

        answer = self.apply(worker(PUSH))

        event = InboundEvent.objects.get()
        self.assertEqual((event.provider, event.event, event.subject), ("github_app", "push", "example/app"))
        self.assertEqual((event.source, event.outcome), ("worker", "applied"))
        self.assertEqual(asked(), PUSHED)
        self.assertEqual(answer["applied"], 1)

    def test_an_action_of_a_declared_event_is_that_event(self):
        self.apply(worker({**PUSH, "event": "pull_request.opened"}))

        self.assertEqual(asked(), PUSHED)

    def test_a_container_change_makes_the_container_readings_due(self):
        """Each container reading a change moves, and once the controller
        stores a recreated container running a digest HQ has not read, the
        registry read starts, once."""

        from hq.domains.control_plane.models import InboundEvent

        from ..report_testing import bridged
        from .test_containers import running

        for action in ("die", "start", "health_status: unhealthy", "oom", "destroy"):
            event = {**DIED, "event": f"docker.container.{action}", "delivery_id": action}
            self.apply({"source": "host", "events": [event]})

        self.assertEqual(
            asked(), sorted([ENVIRONMENT_KIND, "portainer.container", "portainer.image", "portainer.runtime"])
        )
        self.assertEqual(set(InboundEvent.objects.values_list("outcome", flat=True)), {"applied"})

        recreated = running("example-app", "ghcr.io/example/app:v2@sha256:" + "c" * 64)
        with (
            mock.patch("hq.platform.application.outbound_work.start_for_host") as start,
            self.captureOnCommitCallbacks(execute=True),
        ):
            bridged("inventory", {"portainer.container": {"ok": True, "records": [recreated]}})
        start.assert_called_once_with("registry.refresh")

    def test_a_job_systemd_ended_makes_the_unit_reading_due_unless_it_changes_nothing_held(self):
        """For any unit on the host, HQ's or not, as severino-hq-events.service
        tells of systemd's JobRemoved: the unit's name, and the job's id and
        when it was heard as the delivery. A job that failed, timed out or was
        canceled reads the units; one that ended done reads them only where HQ
        holds its unit failed, which the read clears, and is otherwise stored
        with nothing asked, so no pass starts."""

        from hq.domains.control_plane.models import InboundEvent

        from ..inventory_testing import store

        unit = {"load": "loaded", "file_state": "static", "sub": "dead", "read_at": "2026-11-26T11:00:00Z"}
        store(
            "host.unit",
            {**unit, "unit": "example-pull@7ad6909.service", "active": "failed", "result": "exit-code"},
            {**unit, "unit": "example-reconcile.service", "active": "inactive", "result": "success"},
        )
        held = {
            "example-pull@7ad6909.service": "failed",
            "example-reconcile.service": "working",
            "example-new.service": "unread",
        }
        for subject, state in held.items():
            for result in ("done", "failed", "timeout", "canceled"):
                with self.subTest(unit=state, result=result):
                    ReadRequest.objects.all().delete()

                    answer = self.apply({"source": "host", "events": [{
                        "provider": "host", "event": f"unit.job.{result}", "subject": subject,
                        "delivery_id": f"job-4021-{subject}-{result}", "received_at": "2026-11-26T12:00:00Z",
                    }]})  # fmt: skip

                    reads = [] if result == "done" and state != "failed" else ["host.unit"]
                    self.assertEqual((asked(), answer["asked"], answer["applied"]), (reads, reads, 1))
                    self.assertEqual(InboundEvent.objects.get(event=f"unit.job.{result}", subject=subject).reads, reads)
                    self.assertEqual(self.ring.called, bool(reads))

    def test_an_own_run_that_went_wrong_is_stored_and_asks_nothing(self):
        """A job of HQ's own pass or run that failed, timed out or was
        canceled: the read it would ask rings the controller, so a pass that
        failed would ask the next."""

        from hq.domains.control_plane.models import InboundEvent

        for result in ("failed", "timeout", "canceled"):
            with self.subTest(result=result):
                answer = self.apply({"source": "host", "events": [{
                    "provider": "host", "event": f"own_run.{result}", "subject": "severino-hq-controller.service",
                    "delivery_id": f"job-4033-{result}", "received_at": "2026-11-26T12:00:00Z",
                }]})  # fmt: skip

                self.assertEqual((asked(), answer["asked"], answer["applied"]), ([], [], 1))
                self.assertTrue(InboundEvent.objects.filter(event=f"own_run.{result}").exists())
                self.assertFalse(self.ring.called)

    def test_a_cloudflare_alert_makes_its_reading_and_the_alert_history_due(self):
        """As the Worker forwards a Cloudflare notification: its alert_type,
        the account it fired for, and the body's digest as the delivery."""

        self.apply(worker({
            "provider": "cloudflare_api", "event": "tunnel_health_event", "subject": "0123abcd",
            "delivery_id": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            "received_at": "2026-11-26T12:00:00Z",
        }))  # fmt: skip

        self.assertEqual(asked(), ["cloudflare.alert", "cloudflare.tunnel"])

    def test_a_pocket_id_change_has_the_reconcile_read_pocket_id_again_now(self):
        """As the Worker forwards Pocket ID's audit-log stream: each event's
        type, the client it names and its own id. A change to a client has
        the controller's next pass read Pocket ID again, which no sweep does;
        a signed-out session changes nothing HQ reads, and once read again
        nothing more is due."""

        from hq.domains.control_plane.models import ManagedResource, OperationRequest
        from hq.platform.core.testing import declare

        from ..controller import schedule_automatic_operations

        read = timezone.now() - timedelta(minutes=5)
        api = declare("pocket-id-api", "pocket_id.api", generation=1, observed_generation=1, last_observed_at=read)
        event = {"provider": "pocket_id", "received_at": "2026-12-12T14:08:21Z"}

        self.apply(local({**event, "event": "SESSION_REVOKED", "delivery_id": "40076462-b5d1-4957-b607-8d424cbbaaf9"}))
        schedule_automatic_operations("example-controller")
        self.assertFalse(OperationRequest.objects.exists())

        self.apply(local({
            **event, "event": "CLIENT_SECRET_CREATED", "subject": "Example agent",
            "delivery_id": "354d3e9b-1f32-4f0e-90ec-2bd7a53ac5c5",
        }))  # fmt: skip
        schedule_automatic_operations("example-controller")
        queued = OperationRequest.objects.get()
        self.assertEqual((queued.resource, queued.action), (api, OperationRequest.Action.RECONCILE))

        queued.delete()
        ManagedResource.objects.filter(pk=api.pk).update(last_observed_at=timezone.now() + timedelta(seconds=1))
        schedule_automatic_operations("example-controller")
        self.assertFalse(OperationRequest.objects.exists())

    @override_settings(SEVERINO_CLIENT_KEY="tpm:/run/severino-hq-sign/web/sign.sock")
    def test_a_read_no_snapshot_holds_lands_once_it_is_read(self):
        """The reconcile's recheck of Pocket ID and the web's read of its
        signer store no snapshot: an event that asked either is waiting until
        the reconcile reads the resource again, or the web's read ends, and
        read once it has."""

        from hq.domains.control_plane.models import InboundEvent, ManagedResource
        from hq.domains.jobs.models import Job, JobState
        from hq.domains.jobs.testing import held_jobs
        from hq.platform.core.testing import declare

        from ..asks import DONE, QUEUED
        from ..inbound_flow import LANDED, Arrived
        from ..inbound_reads import item_of

        api = declare("pocket-id-api", "pocket_id.api", last_observed_at=timezone.now() - timedelta(minutes=5))
        with held_jobs():
            self.apply(local({
                "provider": "pocket_id", "event": "CLIENT_UPDATED", "subject": "Example agent",
                "delivery_id": "354d3e9b-1f32-4f0e-90ec-2bd7a53ac5c5", "received_at": "2026-12-12T14:08:21Z",
            }))  # fmt: skip
            self.apply({"source": "host", "events": [{
                "provider": "host", "event": "sign_in_key.done", "subject": "severino-hq-sign-probe@web.service",
                "delivery_id": "job-4036-1797085701000000000", "received_at": "2026-12-12T14:08:21Z",
            }]})  # fmt: skip

        def landed() -> dict[str, str]:
            return {
                event.provider: LANDED.of(Arrived.of(item_of(event))).standing.state
                for event in InboundEvent.objects.all()
            }

        self.assertEqual(landed(), {"pocket_id": QUEUED, "host": QUEUED})

        read = timezone.now() + timedelta(seconds=1)
        ManagedResource.objects.filter(pk=api.pk).update(last_observed_at=read)
        Job.objects.filter(kind="sign_in.read").update(state=JobState.SUCCEEDED, finished_at=read)
        self.assertEqual(landed(), {"pocket_id": DONE, "host": DONE})

    def test_a_host_event_outside_the_declaration_makes_nothing_due(self):
        from hq.domains.control_plane.models import InboundEvent

        for event in ("docker.image.pull", "docker", "container.die", "unit.started.again"):
            self.apply({"source": "host", "events": [{**DIED, "event": event, "delivery_id": event}]})

        self.assertEqual(set(InboundEvent.objects.values_list("outcome", flat=True)), {"ignored"})
        self.assertEqual(asked(), [])

    def test_a_replayed_delivery_asks_nothing(self):
        from hq.domains.control_plane.models import InboundEvent

        self.apply(worker(PUSH))
        ReadRequest.objects.all().delete()

        answer = self.apply(worker(PUSH, PUSH))

        self.assertEqual(InboundEvent.objects.count(), 1)
        self.assertEqual(asked(), [])
        self.assertEqual(answer["repeated"], 2)

    def test_an_event_no_declaration_names_is_ignored(self):
        from hq.domains.control_plane.models import InboundEvent

        self.apply(worker({**PUSH, "event": "star.created"}))

        self.assertEqual(InboundEvent.objects.get().outcome, "ignored")
        self.assertEqual(asked(), [])

    def test_a_batch_off_the_contract_is_refused_whole(self):
        from hq.domains.control_plane.models import InboundEvent

        for batch in (
            worker(PUSH, {**PUSH, "provider": "example.elsewhere", "delivery_id": "other"}),
            worker(PUSH, {**PUSH, "delivery_id": "other", "body": {"commits": []}}),
            {"source": "browser", "events": [PUSH]},
        ):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.apply(batch)
        self.assertFalse(InboundEvent.objects.exists())
        self.assertEqual(asked(), [])

    def test_a_batch_with_no_events_says_its_source_is_listening(self):
        from hq.domains.control_plane.models import InboundSource

        from ..inbound_events import channel_standing

        self.assertIsNone(channel_standing(InboundSource.WORKER).seen_at)

        self.apply(worker())

        self.assertIsNotNone(channel_standing(InboundSource.WORKER).seen_at)
        self.assertIsNone(channel_standing(InboundSource.HOST).seen_at)

    def test_a_reconnect_asks_every_reading_its_own_worker_carries(self):
        """A gap in one channel is repaired by reading again what that
        channel carries: Cloudflare's Worker GitHub's, the host's own Pocket
        ID's, and neither the other's."""

        answer = self.apply({**worker(), "reconnected": True})

        self.assertIn("github.repository", asked())
        self.assertNotIn("pocket_id.api", asked())
        self.assertEqual(sorted(answer["asked"]), asked())
        ReadRequest.objects.all().delete()

        self.apply({**local(), "reconnected": True})
        self.assertEqual(asked(), ["pocket_id.api"])
        ReadRequest.objects.all().delete()

        self.apply({**worker(), "reconnected": False})

        self.assertEqual(asked(), [])

    def test_two_events_for_one_repository_make_one_read_of_it(self):
        from ..read_requests import forced_reads

        self.apply(worker(PUSH, {**PUSH, "event": "pull_request.opened", "delivery_id": "second"}))

        reads = forced_reads()
        self.assertEqual(sorted(read.kind for read in reads), PUSHED)
        self.assertEqual({read.subject for read in reads}, {"example/app"})

    def test_each_declared_fact_is_told_from_its_example_until_its_subject_is_read(self):
        """Walks every fact a declaration gives an event, from its example
        body as the Worker forwards it; a replay of an older body stands
        where it was said, and the subject's next read ends what was told."""

        from hq.domains.control_plane.inbound_spec import pointed
        from hq.domains.control_plane.provider_adapters import INBOUND

        from ..inbound_events import told
        from ..moments import moment

        walked = 0
        for provider, spec in INBOUND.items():
            for event, fact in spec.facts.items():
                with self.subTest(provider=provider, event=event):
                    said = fact.read(fact.example)
                    action = pointed(fact.example, spec.action_pointer) if spec.action_pointer else ""
                    subject = pointed(fact.example, spec.subject_pointer)
                    arrived = {
                        **PUSH,
                        "provider": provider,
                        "event": f"{event.partition('.')[0]}.{action}" if action else event,
                        "subject": subject,
                        "delivery_id": f"fact-{walked}",
                        **said,
                    }
                    self.assertEqual(self.apply(worker(arrived))["applied"], 1)
                    self.assertEqual(
                        asked(),
                        sorted(spec.events[event]) if fact.always_asks else [],
                        "a fact that only draws asks nothing",
                    )
                    ReadRequest.objects.all().delete()
                    replayed = {**arrived, "delivery_id": f"replayed-{walked}", "said_at": "2000-01-01T00:00:00Z"}
                    self.apply(worker(replayed))

                    facts = told(provider, {subject: None}).get(subject, {}).get(said["about"], ())
                    self.assertEqual(bool(facts), bool(fact.values), "one that only names what to read lays nothing")
                    if facts:
                        self.assertIsInstance(facts[-1].fact, fact.record)
                        self.assertEqual(facts[-1].said, said["fact"])
                    self.assertEqual(told(provider, {subject: moment(said["said_at"])}), {})
                    ReadRequest.objects.all().delete()
                    if asking := fact.asking:
                        action = pointed(asking, spec.action_pointer) if spec.action_pointer else ""
                        ended = {**arrived, "delivery_id": f"asking-{walked}", **fact.read(asking)}
                        self.apply(
                            worker({**ended, "event": f"{event.partition('.')[0]}.{action}" if action else event})
                        )
                        self.assertEqual(asked(), sorted(spec.events[event]), "a fact that asks makes its readings due")
                        ReadRequest.objects.all().delete()
                    walked += 1
        self.assertTrue(walked, "a declaration gives an event a fact")

    def test_what_is_derived_from_what_was_told_stands_until_an_event_tells_something(self):
        from hq.domains.control_plane.inbound_spec import pointed

        from ..derivations import DERIVATIONS, derivation
        from ..inbound_events import told
        from ..projection import projection_scope

        spec = INBOUND[PROVIDER]
        fact = spec.facts["deployment_status"]
        subject = pointed(fact.example, spec.subject_pointer)
        action = pointed(fact.example, spec.action_pointer)
        telling = {**PUSH, "event": f"deployment_status.{action}", "subject": subject, **fact.read(fact.example)}
        derived = []

        def standing():
            derived.append(told(PROVIDER, {subject: None}))

        answer = derivation("test.told", reads=(), learns=True)(standing)
        self.addCleanup(DERIVATIONS.pop, "test.told", None)

        def ask():
            with projection_scope():
                answer()
            return len(derived)

        ask()
        self.assertEqual(self.apply(worker({**PUSH, "subject": subject}))["applied"], 1)
        self.assertEqual(ask(), 1, "an event that tells nothing leaves it standing")
        self.assertEqual(self.apply(worker({**telling, "delivery_id": "telling"}))["applied"], 1)
        self.assertEqual(ask(), 2, "an event that tells something derives it again")
        self.assertIn(subject, derived[-1])

    def test_events_stored_before_the_routine_window_are_deleted_whatever_their_sender_said(self):
        from hq.domains.control_plane.inbound_spec import pointed
        from hq.domains.control_plane.models import InboundEvent

        from ..inbound import prune_events

        spec = INBOUND[PROVIDER]
        fact = spec.facts["deployment_status"]
        # The older event told a fact, which goes with it.
        older = {**PUSH, "delivery_id": "older", "event": "deployment_status.created", **fact.read(fact.example)}
        self.apply(worker(PUSH, {**older, "subject": pointed(fact.example, spec.subject_pointer)}))
        InboundEvent.objects.update(received_at=timezone.now() - timedelta(days=400))
        InboundEvent.objects.filter(delivery_id="older").update(applied_at=timezone.now() - timedelta(days=400))

        self.assertEqual(prune_events()["deleted"], 1, "it counts the events it deleted")
        self.assertEqual(list(InboundEvent.objects.values_list("delivery_id", flat=True)), [PUSH["delivery_id"]])

    def test_a_pruned_event_leaves_no_row_behind(self):
        from hq.domains.control_plane.models import InboundEvent
        from hq.platform.core.models import AuditLog

        from ..inbound import prune_events

        self.apply(worker(PUSH))
        told = str(InboundEvent.objects.get())
        InboundEvent.objects.update(applied_at=timezone.now() - timedelta(days=400))

        prune_events()

        self.assertFalse(InboundEvent.objects.exists())
        self.assertFalse(AuditLog.objects.filter(object_repr=told).exists())


class BridgeEventsTests(TestCase):
    def test_a_batch_posted_to_the_bridge_makes_its_reading_due(self):
        from hq.domains.control_plane.models import InboundEvent

        with self.captureOnCommitCallbacks(execute=True):
            bridge_client.call("events", worker(PUSH), app=bridge_client.events())

        self.assertEqual(InboundEvent.objects.get().delivery_id, PUSH["delivery_id"])
        self.assertEqual(asked(), PUSHED)


# The tag worker:deploy gives the Worker's version, read where it reads it,
# and an older deploy's tag.
TAG = (Path(settings.BASE_DIR) / "worker/src/generated/deploy-tag").read_text().strip()
OLD = "fedcba9876543210fedcba9876543210"


class EventsWorkerTests(TestCase):
    def test_a_worker_serving_a_version_of_other_routes_is_behind_however_the_deployment_serves_hq(self):
        from hq.platform.application.inbound_events import events_worker
        from hq.platform.application.inventory_testing import store
        from hq.platform.core.stylesheets import SHEETS

        with tempfile.TemporaryDirectory() as collected:
            # As the image's collectstatic leaves it: each sheet named by its content.
            hashed = {sheet: sheet.replace(".css", ".0123456789ab.css") for sheet in SHEETS}
            (Path(collected) / "staticfiles.json").write_text(json.dumps({"version": "1.1", "paths": hashed}))
            image = {"BACKEND": "hq.platform.core.static.HashedStaticStorage"}
            for served in (
                {},
                {"STORAGES": {**settings.STORAGES, "staticfiles": image}, "STATIC_ROOT": collected},
                {"SEVERINO_SITE_NAME": "Example HQ"},
            ):
                for tags, behind in (((TAG,), False), ((OLD,), True), ((TAG, OLD), True), ((), False)):
                    with self.subTest(served=sorted(served), tags=tags), override_settings(**served):
                        versions = [
                            {"id": f"example-{tag}", "number": 1, "percentage": 100 / len(tags), "tag": tag}
                            for tag in tags
                        ]
                        deployments = [{"id": "example-deployment", "versions": versions}] if tags else []
                        store(
                            "cloudflare.worker",
                            {"connection_ref": "example-cloudflare", "name": "hq-events", "deployments": deployments},
                        )

                        self.assertEqual(events_worker().behind, behind)

    def test_each_route_the_worker_serves_is_counted_by_what_it_answered(self):
        from hq.platform.application.inbound_events import events_worker
        from hq.platform.application.inventory_testing import store

        answers = [
            {"route": "/github", "status": 202, "requests": 40, "last_hour": 5},
            {"route": "/github", "status": 401, "requests": 3, "last_hour": 1},
            {"route": "/github", "status": 413, "requests": 2, "last_hour": 0},
            {"route": "/socket", "status": 101, "requests": 4, "last_hour": 0},
            {"route": "/example-retired", "status": 401, "requests": 9, "last_hour": 9},
        ]
        store("cloudflare.worker", {"connection_ref": "example-cloudflare", "name": "hq-events", "answers": answers})

        routes = {route.path: route for route in events_worker().routes}

        # Every route it serves, counted or not, and none it no longer serves.
        self.assertEqual(set(routes), {"/github", "/tailscale", "/cloudflare", "/socket"})
        github = routes["/github"]
        self.assertEqual((github.accepted, github.refused, github.unsigned), (40, 5, 3))
        self.assertEqual((github.accepted_last_hour, github.unsigned_last_hour), (5, 1))
        self.assertEqual((routes["/socket"].accepted, routes["/tailscale"].refused), (4, 0))
        self.assertEqual(github.secret, "GITHUB_WEBHOOK_SECRET")
        # Its tile's figure is a count and its line the other; what each
        # refusal was for is in its panel, and a route nothing refused says
        # only what it accepted.
        self.assertEqual((github.said.short, github.said.because), ("40 accepted", ("5 refused",)))
        self.assertEqual(len(github.said.each), 2)
        self.assertIn("GITHUB_WEBHOOK_SECRET", github.said.each[0])
        self.assertIn("413", github.said.each[1])
        self.assertEqual((routes["/socket"].said.because, routes["/socket"].said.each), ((), ()))

    def test_a_worker_whose_answers_were_not_read_counts_no_route(self):
        from hq.platform.application.inbound_events import events_worker
        from hq.platform.application.inventory_testing import store

        store("cloudflare.worker", {"connection_ref": "example-cloudflare", "name": "hq-events"})

        self.assertIsNone(events_worker().routes)
