"""Outbound work an extension or the host declares, and what HQ derives from it.

Driven through the example plugin, composed as an extension is: its one
``OutboundWork`` declaration, its page, and the host's route, job, control,
capability and audit entries for it. The registry double does what a network
call does as far as the rule can tell (``hq_sdk.testing.reaches_out``), so a
request that reached it would be refused. The host's own work, offered to
nobody, is driven through what its units ask for and its cadence.
"""

import json
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.http import HttpResponse
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    modify_settings,
    override_settings,
    tag,
)
from django.urls import include, path, reverse
from django.utils import timezone

from hq.config.urls import urlpatterns as root_urlpatterns
from hq.domains.control_plane.bridge_actions import ACTIONS
from hq.domains.control_plane.models import ReadRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.jobs import runner
from hq.domains.jobs.models import HEARTBEAT_GRACE, Job
from hq.platform.application import host_work, outbound_work
from hq.platform.application.capabilities import capability_spec, execute_capability
from hq.platform.application.connections.reachable import ConnectionAbility, ConnectionInstance, ConnectionSpec
from hq.platform.application.entity_links import connection_anchor
from hq.platform.application.markup_testing import elements, followed, within
from hq.platform.application.outbound_work import OutboundWork, capability_for, validate
from hq.platform.application.plugin_testing import form_keyed, installed, offering, sibling
from hq.platform.application.security import JOB_INTERFACE, Principal, cli_principal
from hq.platform.application.tests.writers import keyed
from hq.platform.application.work_runs import job_run, standing_of
from hq.platform.core.attribution import outside_every_door
from hq.platform.core.audit_words import title_of, who
from hq.platform.core.models import AuditLog
from hq.platform.core.outbound import serving
from hq.platform.core.testing import operator
from hq.platform.core.tests.estate_sizes import assert_subject_cost_does_not_grow
from hq_sdk.outbound import Failed, ask, run_now
from hq_sdk.testing import OutboundInRequest, held_jobs, reaches_out
from tests.fixtures.example_hq_plugin import outbound as example, registry

EXAMPLE = "tests.fixtures.example_hq_plugin"
SCRIPT = {"X-Requested-With": "XMLHttpRequest"}


def calls_out(request):
    """What the rule exists to stop: a view asking the registry itself."""

    registry.read("first-note")
    return HttpResponse("never")


def entries_shown(page) -> list[str]:
    """The registry's entries as the example's page lists them, one item each, on
    the rows' own lines."""

    return [
        item.words
        for item in elements(page.content.decode(), "li")
        if any(cell.tag == "td" for cell in item.ancestors)
        and not any("row-detail" in up.classes for up in item.ancestors)
    ]


urlpatterns = [
    *root_urlpatterns,
    path("examples/notes/", include(f"{EXAMPLE}.urls")),
    path("examples/inline/", calls_out),
]


class Registry:
    """The registry, as far as the example can tell: it answers, and reaching
    it is a network call."""

    def __init__(self, listed=("alpha", "beta")):
        self.listed = listed
        self.asked: list[str] = []

    def read(self, slug):
        reaches_out()
        self.asked.append(slug)
        if isinstance(self.listed, Exception):
            raise self.listed
        return list(self.listed) if self.listed else None


class Composed:
    """The example plugin installed beside whatever the suite already loads."""

    def setUp(self):
        super().setUp()
        installed = os.environ.get("SEVERINO_HQ_PLUGINS", "")
        composed = mock.patch.dict(
            os.environ,
            {
                "SEVERINO_HQ_PLUGINS": ",".join(part for part in (installed, f"{EXAMPLE}.plugin:plugin") if part),
                # A fixture has no signed approval to be admitted by.
                "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION": "0",
            },
        )
        composed.start()
        self.addCleanup(composed.stop)

        self.registry = Registry()
        reading = mock.patch.object(registry, "read", self.registry.read)
        reading.start()
        self.addCleanup(reading.stop)

        self.user = operator(self.client)
        self.page = reverse("example_plugin:index")
        self.route = reverse("jobs:ask", args=[example.LOOKUP])

    def press(self, subject="first-note", **extra):
        return self.client.post(self.route, form_keyed({"subject": subject, "next": self.page}), **extra)


@override_settings(ROOT_URLCONF=__name__)
@modify_settings(INSTALLED_APPS={"append": EXAMPLE})
class ComposedExample(Composed, TestCase):
    pass


@override_settings(ROOT_URLCONF=__name__)
@modify_settings(INSTALLED_APPS={"append": EXAMPLE})
class AShellWaitsForItsWorkTests(Composed, TransactionTestCase):
    def call(self):
        asked = {"tool": "execute_capability", "arguments": {"name": example.LOOKUP, "target": "first-note"}}
        output = StringIO()
        with mock.patch("sys.stdin", StringIO(json.dumps(asked))):
            call_command("hq_call", stdout=output)
        return json.loads(output.getvalue())

    def test_hq_call_says_how_the_work_it_started_ended(self):
        answer = self.call()
        self.assertEqual((answer["standing"]["state"], answer["result"]["seen"]), ("done", 2))

        self.registry.listed = ()
        with self.assertRaisesMessage(CommandError, "The registry lists nothing for this note."):
            self.call()


class AnExtensionActionAnswersAtOnceTests(ComposedExample):
    def test_the_request_answers_and_the_work_runs_afterwards(self):
        with held_jobs() as held:
            response = self.press(headers=SCRIPT)

            job = Job.objects.get(kind=example.LOOKUP)
            # Answered with the page it was pressed on, which draws the control from what is stored.
            self.assertRedirects(response, self.page, fetch_redirect_response=False)
            self.assertEqual((job.state, job.started_at, job.result), ("queued", None, {}))
            self.assertEqual((job.requested_by, job.request), (self.user, {"subject": "first-note"}))
            # Nothing reached the registry: the request only recorded the ask.
            self.assertEqual(self.registry.asked, [])
            # A page drawn while the work is live follows it as jobs change.
            self.assertEqual(followed(self.client.get(self.page)), ["run"])

            held.run()

        self.assertEqual(self.registry.asked, ["first-note"])
        job.refresh_from_db()
        self.assertEqual((job.state, job.result["entries"]), ("succeeded", ["alpha", "beta"]))
        standing = standing_of(job_run(job))
        self.assertEqual((standing.state, standing.note), ("done", "The registry lists 2 entries."))
        page = self.client.get(self.page)
        self.assertEqual(entries_shown(page), ["alpha", "beta"])
        self.assertEqual(followed(page), [])
        ended = AuditLog.objects.filter(operation_id=str(job.pk), action=AuditLog.Action.DONE).get()
        self.assertEqual((ended.user, ended.metadata["operation"]), (self.user, example.LOOKUP))

    def test_the_page_reaches_nothing_and_a_control_costs_the_same_however_often_it_ran(self):
        def arrange(runs):
            for _ in range(Job.objects.filter(kind=example.LOOKUP).count(), runs):
                with held_jobs() as held:
                    self.press(headers=SCRIPT)
                    held.run()
            self.registry.asked.clear()

        # A control is about its one piece of work, whatever its runs were.
        assert_subject_cost_does_not_grow(
            self, sizes=(1, 3), arrange=arrange, draw=lambda _runs: ask(example.LOOKUP, "first-note")
        )
        self.assertContains(self.client.get(self.page), "Look up")

        control = ask(example.LOOKUP, "first-note")
        self.assertEqual((control.standing.state, control.url, control.value), ("idle", self.route, "first-note"))
        self.assertEqual(self.registry.asked, [])

    def test_a_failure_says_why_and_leaves_what_was_stored(self):
        with held_jobs() as held:
            self.press(headers=SCRIPT)
            held.run()
            self.registry.listed = ()
            self.press(headers=SCRIPT)
            held.run()

        failed = Job.objects.filter(state="failed").get()
        self.assertEqual(failed.error, "The registry lists nothing for this note.")
        page = self.client.get(self.page)
        # The last good reading is still what the page shows, beside the reason.
        self.assertEqual(entries_shown(page), ["alpha", "beta"])
        self.assertContains(page, "The registry lists nothing for this note.")
        self.assertEqual(ask(example.LOOKUP, "first-note").standing.state, "failed")
        self.assertEqual(ask(example.LOOKUP, "second-note").standing.state, "idle")
        audit = AuditLog.objects.filter(operation_id=str(failed.pk), action=AuditLog.Action.FAILED).get()
        self.assertEqual(audit.metadata["failure"]["message"], "The registry lists nothing for this note.")

    def test_one_runs_at_a_time(self):
        with held_jobs() as held:
            self.press(headers=SCRIPT)
            again = self.press(headers=SCRIPT)
            other = self.press("second-note", headers=SCRIPT)

            # The same ask again follows the work already asked for.
            self.assertRedirects(again, self.page, fetch_redirect_response=False)
            # Another subject is told, and nothing is queued behind the first.
            self.assertEqual((other.status_code, other.text), (409, outbound_work.ANOTHER_RUNNING))
            self.assertEqual(Job.objects.count(), 1)
            held.run()

        self.assertEqual(self.registry.asked, ["first-note"])

    def test_work_that_cannot_be_asked_for_says_so_before_any_job(self):
        control = ask(example.LOOKUP, example.ARCHIVED)
        self.assertEqual(control.refusal, "An archived note is not looked up.")

        with held_jobs() as held:
            response = self.press(example.ARCHIVED, headers=SCRIPT)

        self.assertEqual((response.status_code, response.text), (409, "An archived note is not looked up."))
        self.assertEqual((Job.objects.count(), held.waiting), (0, []))


class TheCapabilityIsDerivedTests(ComposedExample):
    def test_a_machine_caller_is_answered_at_once(self):
        caller = Principal("example-agent", "api", frozenset({"notes.write"}))
        with held_jobs() as held:
            result = execute_capability(example.LOOKUP, keyed(), principal=caller, target="first-note")

            self.assertEqual((result["ok"], result["started"]), (True, True))
            self.assertEqual(Job.objects.get(pk=result["job"]).actor, "example-agent")
            self.assertEqual(self.registry.asked, [])
            held.run()

        self.assertEqual(self.registry.asked, ["first-note"])


class NothingLiftsTheRuleTests(ComposedExample):
    """An extension's work reaches out only where HQ runs it off the request."""

    def test_work_run_inside_a_request_is_refused(self):
        request = RequestFactory().post("/examples/notes/")

        with serving(request):
            with self.assertRaises(OutboundInRequest):
                run_now(example.LOOKUP, "first-note", principal=cli_principal())
            with self.assertRaises(OutboundInRequest):
                example.look_up(lambda *said, **how: None, subject="first-note", principal=None)
            with held_jobs() as held:
                self.press(headers=SCRIPT)
                with self.assertRaises(OutboundInRequest):
                    held.run()

        self.assertEqual(self.registry.asked, [])

    def test_a_view_that_calls_out_itself_is_refused_before_the_call_leaves(self):
        with self.assertRaises(OutboundInRequest):
            self.client.get("/examples/inline/")

        self.assertEqual(self.registry.asked, [])


class DeclarationTests(SimpleTestCase):
    def work(self, **changed):
        fields = {
            "name": "example.lookup.run",
            "label": "Look up",
            "summary": "Ask the registry.",
            "required_capability": "notes.write",
            "run": lambda progress, *, subject, principal: {},
        }
        return OutboundWork(**{**fields, **changed})

    def test_a_declaration_hq_could_not_run_fails_when_the_composition_loads(self):
        for changed in (
            {"name": "Not A Name"},
            {"name": "example." + "x" * 64},
            {"label": ""},
            {"label": "x" * 61},
            {"effect": "read"},
            {"run": lambda progress, *, other: {}},
            {"every": timedelta(0)},
            {"every": timedelta(hours=-1)},
            {"every": 3600},
            {"target": example.NOTE, "every": timedelta(days=1)},
            {"verb": "Check now", "every": timedelta(days=1)},
        ):
            with self.subTest(changed), self.assertRaises(ImproperlyConfigured):
                validate(self.work(**changed))
        with self.assertRaises(ImproperlyConfigured):
            validate(object())

    def test_an_extension_cannot_declare_work_the_host_declares(self):
        with (
            host_declares(own()),
            offering_work(self.work(name="example.work")),
            self.assertRaisesMessage(ImproperlyConfigured, "Duplicate outbound work 'example.work'"),
        ):
            outbound_work.declared_work()


class DeclaredWorkRunsOnItsCadenceTests(ComposedExample):
    """Work declared with ``every`` is started by HQ once it is due, and says
    when it next comes due with time alone."""

    def setUp(self):
        super().setUp()
        # Only the example's declarations, whatever else the composition installs:
        # an installed extension's cadence is its own suite's to test.
        own = {work.name: work for work in example.work()}
        self.enterContext(mock.patch("hq.platform.application.outbound_work.declared_work", return_value=own))

    def done(self, ago, state=Job.State.SUCCEEDED, subject=""):
        return Job.objects.create(
            kind=example.REFRESH,
            label="Refresh",
            state=state,
            request={"subject": subject},
            finished_at=timezone.now() - ago,
        ).finished_at

    def started(self):
        """The work started, and when the next comes due."""

        before = set(Job.objects.values_list("pk", flat=True))
        with held_jobs():
            moment = outbound_work.start_due()
        return list(Job.objects.exclude(pk__in=before).values_list("kind", flat=True)), moment

    def test_work_is_started_once_its_cadence_comes_round_and_rests_after_a_failure(self):
        minutes, hours, day = timedelta(minutes=5), timedelta(hours=2), timedelta(days=1)
        failed = {"state": Job.State.FAILED}
        cases = (
            ("never done", (), True, None),
            ("done within its cadence", ((hours, {}),), False, day - hours),
            ("done longer ago than its cadence", ((day + hours, {}),), True, None),
            ("failed just now", ((2 * day, {}), (minutes, failed)), False, runner.RETRY - minutes),
            ("failed longer ago than its rest", ((2 * day, {}), (runner.RETRY, failed)), True, None),
            ("done for one subject", ((minutes, {"subject": "other"}),), True, None),
        )
        for case, runs, starts, comes_due in cases:
            with self.subTest(case):
                Job.objects.all().delete()
                for ago, how in runs:
                    self.done(ago, **how)
                kinds, moment = self.started()
                self.assertEqual(kinds, [example.REFRESH] if starts else [])
                if comes_due is not None:
                    self.assertAlmostEqual(moment, timezone.now() + comes_due, delta=timedelta(seconds=30))

        # One under way is not started again, and its end says when it is next due.
        Job.objects.all().delete()
        Job.objects.create(kind=example.REFRESH, label="Refresh", state=Job.State.RUNNING, request={"subject": ""})
        self.assertEqual(self.started(), ([], None))

    def test_due_work_runs_as_a_job_of_its_own(self):
        with held_jobs() as held:
            outbound_work.start_due()
            held.run()

        job = Job.objects.get(kind=example.REFRESH)
        self.assertEqual((job.state, job.actor, job.result), ("succeeded", runner.SCHEDULER, {"seen": 4}))
        self.assertEqual(self.registry.asked, list(example.NOTES))
        self.assertEqual(self.started(), ([], job.finished_at + timedelta(days=1)))


UNITS = Path(settings.BASE_DIR) / "deploy" / "systemd"


@contextmanager
def host_declares(*works: OutboundWork):
    """The host's own work as ``works``, beside whatever the composition installs."""

    # What the host declares is fixed in a process, so its caches are not keyed on it.
    outbound_work._declared.cache_clear()
    outbound_work._host.cache_clear()
    with mock.patch.object(host_work, "outbound", return_value=works):
        yield


def offering_work(*works: OutboundWork):
    """An example extension installed for the block, declaring ``works``."""

    manifest, contribution = sibling()
    return installed((manifest, replace(contribution, outbound=lambda: works)))


def own(name="example.work", run=lambda progress, *, subject, principal: {}, every=None) -> OutboundWork:
    return OutboundWork(name, "Example work", "", "", run, every=every, offered=False)


class HostWorkTests(TestCase):
    """The host's own work: done as a job for a caller that names it, and
    offered to nobody else."""

    def test_the_bridge_answers_for_work_as_its_job_ended(self):
        def fails(progress, *, subject, principal):
            raise Failed("The index did not answer.")

        action = next(action for action in ACTIONS if action.name == "job")
        for run, state, note in (
            (lambda progress, *, subject, principal: {"read": 3}, "succeeded", None),
            (fails, "failed", "The index did not answer."),
        ):
            with self.subTest(state), host_declares(own(run=run)):
                answer = action.run({"name": "example.work"}, None)
                job = Job.objects.get(pk=answer["job"])
                self.assertEqual((answer["state"], job.state, job.actor), (state, state, runner.SCHEDULER))
                if note:
                    self.assertEqual(answer["note"], note)

    def test_work_already_under_way_is_neither_run_nor_started_again(self):
        Job.objects.create(kind="example.work", label="Example work", state=Job.State.RUNNING)
        work = mock.Mock()
        with host_declares(own(run=lambda progress, *, subject, principal: work())):
            answer = outbound_work.run_for_host("example.work")
            self.assertFalse(outbound_work.start_for_host("example.work"))
        work.assert_not_called()
        self.assertEqual((answer["state"], "job" in answer), ("running", False))

    def test_a_unit_can_name_only_the_hosts_own_work(self):
        """The controller cannot have HQ run work by name that the host did not
        declare for it: an unknown name, an extension's, or work offered as a
        capability, which its own authorization guards."""

        with host_declares(own()), offering_work(own("example.theirs"), *example.work()):
            self.assertIn("example.theirs", outbound_work.declared_work())
            for name in ("example.other", "example.theirs", example.REFRESH):
                with self.subTest(name), self.assertRaisesMessage(ValueError, f"No host work named {name!r}"):
                    outbound_work.run_for_host(name)
                with self.subTest(name), self.assertRaisesMessage(ValueError, f"No host work named {name!r}"):
                    outbound_work.start_for_host(name)
        self.assertFalse(Job.objects.exists())

    def test_it_is_offered_to_nobody(self):
        with host_declares(own()):
            self.assertNotIn("example.work", {spec.name for spec in outbound_work.capability_specs()})
            self.assertIsNone(capability_spec("example.work"))
            with self.assertRaises(LookupError):
                ask("example.work")
            with self.assertRaises(ImproperlyConfigured):
                capability_for(own())
            operator(self.client)
            response = self.client.post(reverse("jobs:ask", args=["example.work"]), form_keyed({}))
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Job.objects.exists())


class StartForHostTests(TransactionTestCase):
    def test_hq_starts_work_on_a_thread_of_its_own(self):
        with host_declares(own()), mock.patch("hq.domains.jobs.runner.threading.Thread") as thread:
            self.assertTrue(outbound_work.start_for_host("example.work"))
        thread.return_value.start.assert_called_once_with()
        self.assertEqual(Job.objects.get().state, Job.State.QUEUED)


class LeftByTheStartTests(TransactionTestCase):
    """What a boot leaves is done on jobs of its own, each started until it is done."""

    def test_one_that_cannot_be_asked_leaves_the_rest_to_start(self):
        broken = replace(
            own(), name="example.broken", due_at_start=mock.Mock(side_effect=RuntimeError("no such table"))
        )
        with (
            host_declares(broken, replace(own(), due_at_start=lambda: True)),
            held_jobs(),
            self.assertLogs("severino.outbound_work", "ERROR"),
        ):
            self.assertIsNone(outbound_work.start_due_at_start())
        self.assertEqual(Job.objects.get().kind, "example.work")

    def test_one_the_last_process_left_running_starts_once_its_job_lapses(self):
        left = Job.objects.create(
            kind="example.work", label="Example work", state=Job.State.RUNNING, heartbeat_at=timezone.now()
        )
        with host_declares(replace(own(), due_at_start=lambda: True)), held_jobs():
            again = outbound_work.start_due_at_start()
            self.assertGreater(again, timezone.now())
            Job.objects.filter(pk=left.pk).update(heartbeat_at=timezone.now() - HEARTBEAT_GRACE)

            self.assertIsNone(outbound_work.start_due_at_start())
        self.assertEqual(set(Job.objects.values_list("state", flat=True)), {Job.State.LOST, Job.State.QUEUED})

    def test_the_reads_a_release_moved_are_asked_once_as_hq(self):
        """A person's read asked before is asked again, its row the job's in
        words, and one only HQ asks for is on no record but its own."""

        for kind in ("github.delivery", "github.repository"):
            ProviderInventory.objects.create(kind=kind, records=[], reachable=True, observed_at=timezone.now())
        before = timezone.now() - timedelta(hours=1)
        asked = ReadRequest.objects.create(kind="github.delivery", requested_at=before)
        with outside_every_door(), held_jobs() as jobs:
            outbound_work.start_due_at_start()
            jobs.run()
            outbound_work.start_due_at_start()

        self.assertEqual(Job.objects.get(kind="hq.start").state, Job.State.SUCCEEDED)
        asked.refresh_from_db()
        self.assertGreater(asked.requested_at, before)
        row = AuditLog.objects.filter(object_id=str(asked.pk), action=AuditLog.Action.UPDATED).get()
        self.assertEqual(who(row).interface, JOB_INTERFACE)
        self.assertIsNotNone(title_of(row.metadata["operation"]))
        hqs = ReadRequest.objects.get(kind="github.repository")
        self.assertFalse(AuditLog.objects.filter(object_type=row.object_type, object_id=str(hqs.pk)).exists())


class HostWorkStartsTests(TestCase):
    def test_hq_starts_each_piece_of_the_hosts_own_work_itself(self):
        """No unit asks for it, so each piece has a cadence, a reading an ask
        starts it for, or a start it is due at."""

        for work in outbound_work.host_work():
            with self.subTest(work.name):
                self.assertTrue(work.every or work.reads or work.due_at_start)


@tag("source")
class ShippedUnitTests(TestCase):
    def test_nothing_shipped_starts_a_process_in_the_web_container(self):
        for unit in UNITS.glob("*.service"):
            with self.subTest(unit=unit.name):
                self.assertNotIn("manage.py", unit.read_text())


class HostCadenceTests(TestCase):
    def test_work_that_takes_readings_is_done_as_often_as_its_most_often_read_reading(self):
        # Each reading read a clock of its own, none of them a day.
        read = sorted({kind for work in host_work.outbound() for kind in work.reads if kind in host_work.OBSERVATIONS})
        clocked = dict(host_work.OBSERVATIONS) | {
            kind: replace(host_work.OBSERVATIONS[kind], every=timedelta(hours=index + 2))
            for index, kind in enumerate(read)
        }
        with mock.patch.object(host_work, "OBSERVATIONS", clocked):
            reading = [work for work in host_work.outbound() if work.reads and set(work.reads) <= set(clocked)]

        self.assertTrue(reading)
        for work in reading:
            with self.subTest(work=work.name):
                self.assertEqual(work.every, min(clocked[kind].every for kind in work.reads))


class ARefusedCommandIsDrawnUnusableTests(ComposedExample):
    def test_a_row_offering_refused_work_says_why_and_cannot_be_pressed(self):
        """A command that would refuse now is offered as unusable, saying why, wherever
        it is drawn, from the refusal its one declaration makes."""

        rows = tuple(
            ConnectionInstance(
                note, note, "registry", "good", "Read", ability_names=("notes.lookup",), credential_model="none"
            )
            for note in (example.ARCHIVED, "first-note")
        )
        lookup = ConnectionAbility(
            "notes.lookup", "Look up", "Ask about this note.", grant="none", capability=example.LOOKUP
        )
        notes = ConnectionSpec(
            "example.notes", "Notes", "The registry's notes.", "notes.read", lambda: rows, abilities=(lookup,)
        )
        with offering(notes):
            page = self.client.get(reverse("control_plane:connections"))
        # Read on its own row, so what another installed extension offers on the page is not counted.
        archived, first = (within(page, "id", connection_anchor(row.id)) for row in rows)

        (unusable,) = (element for element in archived if element.attrs.get("aria-disabled") == "true")
        self.assertEqual(unusable.words, "Look up")
        self.assertFalse(unusable.attrs.keys() & {"href", "formaction"})
        # Its reason is words on its row, never a title alone.
        self.assertTrue(any("An archived note is not looked up." in element.words for element in archived))
        # The note that can be looked up is offered live, about its own row.
        self.assertFalse([element for element in first if element.attrs.get("aria-disabled") == "true"])
        (live,) = (element for element in first if "href" in element.attrs and element.words == "Look up")
        self.assertEqual(parse_qs(urlsplit(live.attrs["href"]).query)["target"], ["first-note"])
