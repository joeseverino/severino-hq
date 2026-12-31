"""An event HQ is told of makes the readings its provider declares due, once
per delivery, and makes nothing due that no declaration names."""

import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent
from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, PULL_REQUEST_KIND, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED, REHEARSAL_KIND
from hq.domains.control_plane.provider_adapters.github import INBOUND, KIND as DELIVERY, PROVIDER
from hq.domains.control_plane.tests import bridge_client
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare

from .. import reading_due
from ..dependency_updates import RUN_NOW
from ..inventory_testing import asked_kinds, nothing_asked, store
from .test_dependency_updates import opted_in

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


# What a push to a repository HQ is not deployed from makes due.
PUSHED = sorted(set(INBOUND[PROVIDER].events["push"]) - {DELIVERY})
LONG_AGO = datetime(1999, 1, 1, tzinfo=UTC)


def worker(*events: dict) -> dict:
    return {"source": "worker", "events": list(events)}


def local(*events: dict) -> dict:
    """As the listener on the Worker on HQ's own host posts them."""

    return {"source": "local", "events": list(events)}


class ApplyEventsTests(TestCase):
    def setUp(self):
        nothing_asked()

    def apply(self, batch: dict) -> dict:
        from .. import cadence
        from ..report_testing import bridged

        with (
            mock.patch.object(cadence, "_ring", return_value=True) as self.ring,
            self.captureOnCommitCallbacks(execute=True),
        ):
            return bridged("events", batch)

    def test_an_event_is_stored_once_and_makes_due_what_its_declaration_reads(self):
        """An event no declaration names is stored and makes nothing due, and so
        does a run of HQ's own that went wrong: the read it would ask rings the
        controller, so a pass that failed would ask the next."""

        alert = {**PUSH, "provider": "cloudflare_api", "event": "tunnel_health_event", "subject": "0123abcd"}
        moved = sorted(CONTAINER_CHANGED)
        died = ("die", "start", "health_status: unhealthy", "oom", "destroy")
        for source, event, reads in (
            ("worker", PUSH, PUSHED),
            ("worker", {**PUSH, "event": "pull_request.opened"}, PUSHED),
            ("worker", alert, ["cloudflare.alert", "cloudflare.tunnel"]),
            *(("host", {**DIED, "event": f"docker.container.{action}"}, moved) for action in died),
            *(("host", {**DIED, "event": f"own_run.{ending}"}, []) for ending in ("failed", "timeout", "canceled")),
            ("host", {**DIED, "event": "machine.started", "subject": ""}, ["host.reboot", "host.unit"]),
            ("worker", {**PUSH, "event": "star.created"}, None),
            *(
                ("host", {**DIED, "event": undeclared}, None)
                for undeclared in ("docker.image.pull", "docker", "container.die", "unit.started.again")
            ),
        ):
            with self.subTest(event=event["event"]):
                nothing_asked()
                InboundEvent.objects.all().delete()
                answer = self.apply({"source": source, "events": [event]})
                stored = InboundEvent.objects.get()
                self.assertEqual((asked_kinds(), sorted(answer["asked"])), (reads or [], reads or []))
                self.assertEqual((stored.source, stored.subject), (source, event["subject"]))
                self.assertEqual(stored.outcome, "ignored" if reads is None else "applied")
                self.assertEqual(self.ring.called, bool(reads))

    def test_a_recreated_container_on_a_digest_hq_has_not_read_starts_the_registry_read_once(self):
        from hq.domains.jobs.models import Job
        from hq.domains.jobs.testing import held_jobs

        from .. import outbound_work
        from ..report_testing import bridged
        from .test_containers import running

        recreated = running("example-app", "ghcr.io/example/app:v2@sha256:" + "c" * 64)
        started = Job.objects.filter(kind="registry.refresh")
        # With no kind HQ reads itself due by its own clock.
        reading_due.declare({})
        with held_jobs():
            outbound_work.start_due()
            self.assertFalse(started.exists())
            bridged("inventory", {"portainer.container": {"ok": True, "records": [recreated]}})
            for _ in range(2):
                outbound_work.start_due()
        self.assertEqual(started.count(), 1)

    def test_a_job_systemd_ended_makes_the_unit_reading_due_unless_it_changes_nothing_held(self):
        """For any unit on the host, HQ's or not, as severino-hq-events.service
        tells of systemd's JobRemoved: the unit's name, and the job's id and
        when it was heard as the delivery. A job that failed, timed out or was
        canceled reads the units; one that ended done reads them only where HQ
        holds its unit running or failed, or was last told it went wrong, which the read
        clears, or where the unit works only while active, though HQ read it
        active before the machine restarted, and is otherwise stored with
        nothing asked, so no pass starts."""

        from ..inventory_testing import store

        unit = {"load": "loaded", "file_state": "static", "sub": "dead", "read_at": "2026-11-26T11:00:00Z"}
        store(
            "host.unit",
            {**unit, "unit": "example-pull@7ad6909.service", "active": "failed", "result": "exit-code"},
            {**unit, "unit": "example-reconcile.service", "active": "inactive", "result": "success"},
            {**unit, "unit": "example-check.service", "active": "activating"},
            {**unit, "unit": "run-example.mount", "active": "active"},
        )
        held = {
            "example-pull@7ad6909.service": "failed",
            "example-reconcile.service": "working",
            "example-check.service": "running",
            "example-new.service": "unread",
            "run-example.mount": "kept active",
        }
        for subject, state in held.items():
            for turn, result in enumerate(("done", "failed", "timeout", "canceled", "done")):
                with self.subTest(unit=state, result=result, turn=turn):
                    nothing_asked()

                    answer = self.apply({"source": "host", "events": [{
                        "provider": "host", "event": f"unit.job.{result}", "subject": subject,
                        "delivery_id": f"job-{turn}-{subject}-{result}", "received_at": "2026-11-26T12:00:00Z",
                    }]})  # fmt: skip

                    reads = [] if not turn and state not in ("failed", "running", "kept active") else ["host.unit"]
                    self.assertEqual((asked_kinds(), answer["asked"], answer["applied"]), (reads, reads, 1))
                    self.assertEqual(
                        InboundEvent.objects.get(delivery_id=f"job-{turn}-{subject}-{result}").reads, reads
                    )
                    self.assertEqual(self.ring.called, bool(reads))

    def test_a_pocket_id_change_has_the_reconcile_read_pocket_id_again_now(self):
        """As the Worker forwards Pocket ID's audit-log stream: each event's
        type, the client it names and its own id. A change to a client has
        the controller's next pass read Pocket ID again, which no sweep does;
        a signed-out session changes nothing HQ reads, and once read again
        nothing more is due."""

        from hq.domains.control_plane.models import OperationRequest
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
        read = timezone.now() + timedelta(seconds=1)
        reading_due.settle(reading_due.of("pocket_id.api", (api.key,)), read, read + timedelta(hours=12))
        schedule_automatic_operations("example-controller")
        self.assertFalse(OperationRequest.objects.exists())

    @override_settings(SEVERINO_CLIENT_KEY="tpm:/run/severino-hq-sign/web/sign.sock")
    def test_a_read_no_snapshot_holds_lands_once_it_is_read(self):
        """The reconcile's recheck of Pocket ID and the web's read of its
        signer store no snapshot: an event that asked either is waiting until
        the reconcile reads the resource again, or the web's read ends, and
        read once it has."""

        from hq.domains.control_plane.models import ManagedResource
        from hq.domains.jobs.models import Job, JobState
        from hq.domains.jobs.testing import held_jobs
        from hq.platform.core.testing import declare

        from ..asks import DONE, QUEUED
        from ..inbound_flow import LANDED, Arrived
        from ..inbound_reads import events, item_of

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
            return {event.provider: LANDED.of(Arrived.of(item_of(event))).standing.state for event in events()}

        self.assertEqual(landed(), {"pocket_id": QUEUED, "host": QUEUED})

        read = timezone.now() + timedelta(seconds=1)
        ManagedResource.objects.filter(pk=api.pk).update(last_observed_at=read)
        Job.objects.filter(kind="sign_in.read").update(state=JobState.SUCCEEDED, finished_at=read)
        self.assertEqual(landed(), {"pocket_id": DONE, "host": DONE})

    def test_hqs_own_ask_leaves_no_audit_row_and_a_persons_keeps_each_of_its_own(self):
        """A person who asks for what an event already made due is on the record, and what HQ asked itself is not."""

        from hq.platform.core.bindings import audit_operation
        from hq.platform.core.models import AuditLog
        from hq.platform.core.testing import operator

        from .. import cadence
        from ..resources import list_resource
        from ..security import cli_principal, web_principal

        self.apply(worker(PUSH))
        rows = AuditLog.objects.filter(object_type="Read request")
        self.assertEqual(rows.count(), 0)
        # The event's way opens no log that holds nothing of it.
        (event,) = list_resource("inbound_events", {}, principal=cli_principal())["items"]
        self.assertEqual((event["audit"], bool(event["reads"])), ("", True))

        with audit_operation(operation="example.read", principal=web_principal(operator())):
            cadence.ask(reads=("github.repository",), subject=PUSH["subject"])

        self.assertEqual(rows.get().message, "Requested a refresh of GitHub repository example/app")

    def test_a_replayed_delivery_asks_nothing(self):

        self.apply(worker(PUSH))
        nothing_asked()

        answer = self.apply(worker(PUSH, PUSH))

        self.assertEqual(InboundEvent.objects.count(), 1)
        self.assertEqual(asked_kinds(), [])
        self.assertEqual(answer["repeated"], 2)

    def test_a_batch_off_the_contract_is_refused_whole(self):

        for batch in (
            worker(PUSH, {**PUSH, "provider": "example.elsewhere", "delivery_id": "other"}),
            worker(PUSH, {**PUSH, "delivery_id": "other", "body": {"commits": []}}),
            {"source": "browser", "events": [PUSH]},
        ):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.apply(batch)
        self.assertFalse(InboundEvent.objects.exists())
        self.assertEqual(asked_kinds(), [])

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
        ID's, and neither the other's. The host's watcher starts with the
        machine, so whether a restart still waits is among its own."""

        answer = self.apply({**worker(), "reconnected": True})

        self.assertIn("github.repository", asked_kinds())
        self.assertEqual(sorted(answer["asked"]), asked_kinds())
        nothing_asked()

        answer = self.apply({**local(), "reconnected": True})
        self.assertEqual(
            (answer["asked"], asked_kinds()), (["pocket_id.api"], []), "a reconcile reads it, and no sweep"
        )
        nothing_asked()

        self.apply({"source": "host", "events": [], "reconnected": True})
        self.assertIn("host.reboot", asked_kinds())
        nothing_asked()

        self.apply({**worker(), "reconnected": False})

        self.assertEqual(asked_kinds(), [])

    def test_a_source_resumes_after_the_last_event_hq_took_whole(self):
        def last(source: str) -> int:
            return bridge_client.call("last-event", app=bridge_client.events(), source=source)["last_event_id"]

        self.assertEqual(last("worker"), 0)
        self.apply({**worker(PUSH), "last_event_id": 7})
        # One that names none, as a listener of the release before posts, moves nothing.
        self.apply(worker())
        self.assertEqual((last("worker"), last("local")), (7, 0))

        missed = {**PUSH, "delivery_id": "example-missed"}
        with (
            mock.patch("hq.platform.application.inbound.ask", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.apply({**worker(missed), "last_event_id": 8})
        self.assertEqual((last("worker"), InboundEvent.objects.count()), (7, 1))

        # A log that began again holds no event to resume after until it names one.
        self.apply({**worker(), "reconnected": True})
        self.assertEqual(last("worker"), 0)

    def test_each_declared_fact_is_told_from_its_example_until_its_subject_is_read(self):
        """Walks every fact a declaration gives an event, from its example
        body as the Worker forwards it; a replay of an older body stands
        where it was said, and the subject's next read ends what was told. A
        push to the default branch asks its repository's run too, while HQ
        holds a pull request of Renovate's there, and what moves HQ's deploy
        or ends its rehearsal has that read again, whatever else the event asks."""

        from hq.domains.control_plane.inbound_spec import pointed
        from hq.domains.control_plane.provider_adapters import INBOUND

        from ..inbound_events import told
        from ..moments import moment

        opted_in("app", "https://github.com/example/app")
        pull = {"repository": "example/app", "number": 9, "branch": "renovate/example", "title": "Update example"}
        store(REPOSITORY_KIND, {"repository": "example/app", "connection_ref": "example"})
        store(PULL_REQUEST_KIND, {**pull, "connection_ref": "example"})
        extensions = [{"plugin": "example", "pinned": "b" * 40, "running": "a" * 40}]
        declare("delivery", DELIVERY, {"repository": "example/app"}, status={"extensions": extensions})
        moved, apart = [], INBOUND[PROVIDER].where

        def due(event):
            """What the event asked for of its declaration's, but what only some of its events change, kept apart."""

            found = asked_kinds()
            moved.extend((event, kind) for kind in found if kind in apart)
            nothing_asked()
            return [kind for kind in found if kind not in apart]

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
                    reads = sorted(set(spec.events[event]) - set(apart))
                    self.assertEqual(
                        due(event),
                        reads if not fact.asking and fact.asks_when else [],
                        "a fact that only draws asks nothing",
                    )
                    replayed = {**arrived, "delivery_id": f"replayed-{walked}", "said_at": "2000-01-01T00:00:00Z"}
                    self.apply(worker(replayed))

                    facts = told(provider, {subject: LONG_AGO}).get(subject, {}).get(said["about"], ())
                    self.assertEqual(bool(facts), bool(fact.values), "one that only names what to read lays nothing")
                    if facts:
                        self.assertIsInstance(facts[-1].fact, fact.record)
                        self.assertEqual(facts[-1].said, said["fact"])
                    self.assertEqual(told(provider, {subject: moment(said["said_at"] or arrived["received_at"])}), {})
                    nothing_asked()
                    if asking := fact.asking:
                        action = pointed(asking, spec.action_pointer) if spec.action_pointer else ""
                        ended = {**arrived, "delivery_id": f"asking-{walked}", **fact.read(asking)}
                        self.apply(
                            worker({**ended, "event": f"{event.partition('.')[0]}.{action}" if action else event})
                        )
                        self.assertEqual(
                            due(event),
                            sorted([*reads, *([DEPENDENCY_RUN_KIND] if event in spec.starts else [])]),
                            "a fact that asks makes its readings due",
                        )
                    walked += 1
        self.assertTrue(walked, "a declaration gives an event a fact")
        for subject in ("example/app", "example/other"):
            self.apply(
                worker({**PUSH, "event": "deployment_review.requested", "subject": subject, "delivery_id": subject})
            )
            due(f"a deploy of {subject} held for review")
        # Each on the default branch of the repository HQ is deployed from.
        self.assertEqual(
            sorted(moved),
            [
                ("a deploy of example/app held for review", DELIVERY),
                ("push", DELIVERY),
                ("workflow_job", REHEARSAL_KIND),
                ("workflow_run", DELIVERY),
            ],
        )
        (rung,) = AuditLog.objects.filter(object_type=RUN_NOW)
        self.assertEqual(rung.metadata["pushed"], INBOUND[PROVIDER].facts["push"].asking["after"])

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
            derived.append(told(PROVIDER, {subject: LONG_AGO}))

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
        from hq.platform.core.models import AuditLog

        from ..inbound import prune_events

        spec = INBOUND[PROVIDER]
        fact = spec.facts["deployment_status"]
        # The older event told a fact, which goes with it.
        older = {**PUSH, "delivery_id": "older", "event": "deployment_status.created", **fact.read(fact.example)}
        self.apply(worker(PUSH, {**older, "subject": pointed(fact.example, spec.subject_pointer)}))
        long_ago = timezone.now() - timedelta(days=400)
        InboundEvent.objects.update(received_at=long_ago)
        InboundEvent.objects.filter(delivery_id="older").update(applied_at=long_ago)
        told = str(InboundEvent.objects.get(delivery_id="older"))

        self.assertEqual(prune_events()["deleted"], 1, "it counts the events it deleted")

        self.assertEqual(list(InboundEvent.objects.values_list("delivery_id", flat=True)), [PUSH["delivery_id"]])
        self.assertFalse(AuditLog.objects.filter(object_repr=told).exists())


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

        # Answers that were not read count no route.
        store("cloudflare.worker", {"connection_ref": "example-cloudflare", "name": "hq-events"})
        self.assertIsNone(events_worker().routes)
