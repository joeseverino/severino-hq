"""Every tool takes its data by one name from one registry."""

import os
import re
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db.models import UUIDField
from django.test import Client, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from hq.config import sandbox
from hq.domains.control_plane.models import ApprovalRequest, OperationRequest, WorkflowEnd, WorkflowInstance
from hq.domains.control_plane.playbook_models import SourceProposal
from hq.domains.projects.models import Project
from hq.platform.application import app_release_runs, derivations, plugin_testing
from hq.platform.application.app_update_approval import APPROVE, reached
from hq.platform.application.app_update_flow import UPDATE as UPDATE_FLOW
from hq.platform.application.app_update_open import FIX, proposal_of
from hq.platform.application.app_updates import app_updates
from hq.platform.application.asks import FAILED
from hq.platform.application.automation_adoption import operation_registry
from hq.platform.application.automation_runs import capability_name
from hq.platform.application.capabilities import refusal
from hq.platform.application.containers.hardening import help_for
from hq.platform.application.containers.running import containers
from hq.platform.application.containers.standard import STANDARD
from hq.platform.application.dashboard import readable_notifications
from hq.platform.application.decisions import Doing, decision, doing, item_anchor
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.findings.derived import raised_findings
from hq.platform.application.held_answer import pending
from hq.platform.application.infrastructure import declaration
from hq.platform.application.instance_rows import carried, open_row, opened
from hq.platform.application.instances import instances
from hq.platform.application.labels import restates
from hq.platform.application.markup_testing import select
from hq.platform.application.notifications import row_value
from hq.platform.application.problems import problems_about
from hq.platform.application.projection import projection_scope
from hq.platform.application.record_errors import PolicyError, RecordNotFound
from hq.platform.application.record_ways import way_here
from hq.platform.application.resources import list_resource
from hq.platform.application.restart_flow import RESTART
from hq.platform.application.security import WEB_INTERFACE, web_principal
from hq.platform.application.sequence_reads import addressed, get_sequence, list_sequences
from hq.platform.application.sequences import SequenceSpec, declared
from hq.platform.application.tests.consent import decided
from hq.platform.application.tests.finding_offers import every_door_offers_one_answer
from hq.platform.application.tests.test_container_standard import NO_PLAYBOOK
from hq.platform.application.workflow_pages import workflow_page
from hq.platform.core import seeded_updates, seeds
from hq.platform.core.audit import Unattributed
from hq.platform.core.example_estate import example_owner
from hq.platform.core.example_estate.automation import EARLIER_HEAD, HOST_APPLY, NEWEST_HEAD, SETUP_ROLE
from hq.platform.core.example_estate.names import MACHINE, OWNER_USERNAME
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog, DismissedNotification
from hq.platform.core.stored_json import refusals
from hq.platform.core.testing import person, thrown_away
from hq.platform.core.tests.browser import estate_pages
from hq.platform.search_index.backends import DRAWN
from hq.platform.search_index.in_place import index_of
from hq.platform.search_index.registry import by_scope

# The sets only tests build are registered as their modules load, which a lazy
# import would leave to whichever test read one first.
import_module("hq.platform.core.tests.crowding")
import_module("hq.platform.core.tests.test_browser_derived_fixtures")
# How a condition's own fields would read as a line of a search result, its status a yes or a no.
_CONDITION = re.compile(r"Status: (?:yes|no)$|(?:Reason|Message|Since): ")


def _hash(line: str) -> bool:
    """Whether ``line`` says a commit or a content digest whole, and nothing else."""

    return bool(re.fullmatch(r"(?:.*: )?(?:[0-9a-f]{40}|[0-9a-f]{64})", line))


@tag("walk")
class BuiltTests(TestCase):
    def test_a_set_is_built_under_the_settings_it_is_shown_under(self):
        shown = seeds.Seed(lambda _owner: None, frozendict(SEVERINO_POSTURE="advanced"))
        with mock.patch.dict(seeds.SEEDS, {"example-set": shown}), seeds.built("example-set") as owner:
            self.assertEqual(settings.SEVERINO_POSTURE, "advanced")
            self.assertEqual(owner.username, OWNER_USERNAME)

        self.assertEqual(settings.SEVERINO_POSTURE, "")

    def test_only_a_set_that_scales_is_planted_at_a_scale(self):
        with self.assertRaises(seeds.SeedRefused):
            seeds.plant("empty", example_owner(), 2)
        self.assertFalse(seeds.records_held())

    @tag("heavy")
    def test_each_set_loads_through_its_shapes_and_stands_where_its_examples_say(self):
        """Every set built once: each stored value loads through its declared
        shape, and each workflow example's subject stands at its step, as one
        row in Notifications in the group it says, offering the person the press it says, which rests where it did what it asked on
        every page a step names (``estate_pages.press_each``). A set that
        scales is planted at a tenth, where every variant it cycles through is
        still stored. What one set alone shows is held on this build of it
        (``alone``), and every build gives each record the same address: the
        estate built for the showcase's settings and for the others', where
        ``reading`` adds no record to it, and a set planted on it twice."""

        examples: dict[str, list] = {}
        for spec in declared():
            for name, example in spec.examples.items():
                examples.setdefault(example.seed, []).append((spec, name, example))
        # A seed no set is named for would leave its examples unwalked.
        self.assertEqual(examples.keys() - seeds.SEEDS.keys(), set())

        def holds(seed, owner):
            with self.subTest(seed=seed):
                self.assertEqual([str(refused) for refused in refusals()], [])
                # However the set stored its records, search stands for exactly what they say (FTS5's own check, sqlite.org/fts5.html).
                with connection.cursor() as cursor:
                    for index in (DRAWN, *(index_of(each) for each in by_scope().values() if each.in_place)):
                        cursor.execute(f"INSERT INTO {index}({index}, rank) VALUES ('integrity-check', 1)")
                    # No result shows a condition's fields or a hash for a value, whatever kind it is.
                    shown = [
                        f"SELECT body FROM {index_of(each)}_words" for each in by_scope().values() if each.in_place
                    ]
                    cursor.execute(" UNION ALL ".join(("SELECT body FROM search_index_searchdocument", *shown)))
                    lines = {line for (body,) in cursor.fetchall() for line in body.splitlines()}
                    self.assertEqual([each for each in lines if _CONDITION.match(each) or _hash(each)], [])
            pages = {}
            with projection_scope():
                waiting = pending(principal=web_principal(owner), limit=None)
                # A row carries a held request only while it waits (``held_answer.held_in``), so
                # a set where none waits and no example stands has nothing in Notifications to hold.
                notified = readable_notifications(web_principal(owner)) if waiting or seed in examples else []
                listed_now = list_sequences(principal=web_principal(owner), limit=100) if seed in examples else {}
                current = {each["instance"] for each in listed_now.get("items", ())}
                # One piece of work is one instance of a workflow, however many keys it is filed under.
                filed = [(each.spec.name, work.pk) for each in instances().values() for work in each.row.runs]
                raised = raised_findings(principal=web_principal(owner))
                with self.subTest(seed=seed):
                    for finding in raised:
                        every_door_offers_one_answer(self, finding)
            # Each held request is in Notifications once: its own row, or the row of the instance it was asked in.
            with self.subTest(seed=seed):
                self.assertEqual(
                    sorted(item["asked"] for item in notified if item["asked"]), sorted(str(row.pk) for row in waiting)
                )
                self.assertEqual(sorted({str(each) for each in filed if filed.count(each) > 1}), [])
                # It stands on the page of the one machine it is asked on, else of the record it changes.
                about = {held["asked"]: (held["subject"] or {}).get("url") for held in notified if held["asked"]}
                for held in waiting:
                    if declaration(held.resource_kind, held.resource_key):
                        here = problems_about(about[str(held.pk)] or "", web_principal(owner))
                        self.assertIn(str(held.pk), [row["asked"] for row in here])
                # A row a request is decided on says who asked and how it stands, whoever raised the row.
                self.assertEqual(
                    [each["key"] for each in notified if each["asked"] and not (each["asked_by"] and each["standing"])],
                    [],
                )
                # A row under Waiting asks the person for nothing: it offers no press.
                self.assertEqual(
                    [
                        item["key"]
                        for item in notified
                        if doing(item) == Doing.WAIT
                        and any(link.capability and not link.refusal for link in decision(item)["actions"])
                    ],
                    [],
                )
            for spec, name, example in examples.get(seed, ()):
                with self.subTest(spec.name, seed=seed, example=name), projection_scope(), frozen():
                    reader = web_principal(owner)
                    subject = spec.now(reader).get(example.key)
                    instance = f"{spec.name}:{spec.instance(example.key, subject) if subject else example.key}"
                    sequence = spec.of(subject, example.key) if subject else listed(instance)
                    # Its instance has one row in Notifications, in the group its step puts it in,
                    # leading, while HQ moves it, to its one page, which says it the same once it ended.
                    read = get_sequence(instance, principal=reader)
                    # The record's own key names what the instance its work is filed under does.
                    named = get_sequence(f"{spec.name}:{example.key}", principal=reader) if subject else read
                    self.assertEqual(named, read, f"{name}: {example.key} beside {instance}")
                    self.assertIn(example.says, (sequence.at or sequence.steps[-1]).standing.said, name)
                    if subject:
                        found = addressed(f"{spec.name}:{example.key}", reader)
                        self.assertEqual(found.row, addressed(instance, reader).row, name)
                        drawn = workflow_page(f"{spec.name}:{example.key}", read["url"], user=owner)
                        self.assertEqual(drawn, workflow_page(instance, read["url"], user=owner), name)
                    rows = [item for item in notified if item["instance"] == instance]
                    self.assertEqual(
                        [doing(item) for item in rows],
                        [example.row] if example.row else [],
                        f"{name}: the rows of {instance}",
                    )
                    for item in rows:
                        if item["under_way"]:
                            self.assertEqual(item["url"], read["url"], f"{name}: the lead of {instance}")
                    # The page of the record it is a way of holds that row, and only it says the way.
                    if spec.record and subject:
                        url = reverse("control_plane:detail", kwargs={"key": example.key})
                        here = way_here(url, web_principal(owner), (sequence,))
                        held = [item["key"] for item in here.problems if item["key"] in {row["key"] for row in rows}]
                        self.assertEqual(held, [row["key"] for row in rows], f"{name}: the page of {example.key}")
                    # Where its row is its step's (``instances.row``), its latest word is one
                    # unclosed phrase saying nothing its title or mark says.
                    for own in (item for item in rows if f":finding:{instance}" in item["key"] and not item["held"]):
                        said, mark = own["gist"], own["standing"]["label"] if own["standing"] else ""
                        place = own["claim"].rpartition(" on ")[2] if " on " in own["claim"] else ""
                        self.assertFalse(
                            said.endswith(".")
                            or "·" in said
                            or (mark and restates(said, mark, opening=True))
                            or (place and restates(said, place, inside=True)),
                            f"{name}: {own['claim']!r} says {said!r}",
                        )
                    # An agent reads the same row in the workflow's answer.
                    self.assertEqual(read["row"], example.row, f"{name}: the answer of {instance}")
                    # Its list answers it unasked while its row waits, and one on a clock of its own
                    # once it failed too, whose row its cause's may fold.
                    if example.row or spec.clocked:
                        waits = bool(example.row) or example.state == FAILED
                        self.assertEqual(instance in current, waits, f"{name}: {instance} in the list")
                    # Its own page, and each step's: HQ's own, a provider's (a pull request on GitHub)
                    # being no press of HQ's.
                    pages[read["url"]] = None
                    pages |= dict.fromkeys(
                        step.standing.url
                        for each in sequence.steps
                        for step in (each, *each.parts)
                        if step.standing.url.startswith("/")
                    )
                    # A step a run of HQ's finished says when it did.
                    done = [step for step in sequence.steps if step.done and step.standing.url.startswith("/")]
                    runs = [step for step in done if "/runs/" in step.standing.url]
                    self.assertEqual([step.title for step in runs if step.ended is None], [], f"{name}: {instance}")
                    at, yours = sequence.at, sequence.yours
                    self.assertEqual(
                        ((spec.declared(at), at.standing.state) if at else (None, ""), yours.title if yours else ""),
                        (
                            (example.at, example.state),
                            example.yours.title if example.yours else "",
                        ),
                        f"{name}: {[(step.title, step.standing.label) for step in sequence.steps]}",
                    )
                    if spec.name not in filed_flat:
                        filed_flat.add(spec.name)
                        self.filing_costs_the_same_however_many_are_open(spec, instance.partition(":")[2])
            if pages:
                pressed.append(self.presses_rest_where_they_did_what_they_asked(seed, owner, pages))

        pressed: list[int] = []
        filed_flat: set[str] = set()
        alone = {
            "restart-ready": (self.a_reader_who_sees_no_machine_is_offered_no_restart,),
            "update-applied-dismissed": (self.every_surface_agrees_on_what_its_reader_dismissed,),
            "unattended": (self.a_run_waiting_on_a_silent_playbook_worker_is_kept_on_the_dashboard,),
            "app-updates": (self.a_container_is_offered_fix_exactly_where_hq_can_propose_it,),
            "app-update-ahead-of-setup": (
                self.a_commit_is_said_ahead_of_its_setup_only_while_hq_knows_the_machine_lacks_it,
                self.only_a_setup_whose_paths_take_a_file_of_the_apps_folders_releases_them,
            ),
            "app-update-changes-setup": (self.an_approval_without_the_setup_it_names_is_stale,),
        }
        compared = {"showcase": "the estate", "reading": "the estate", "held-run-asked": "held-run-asked"}
        addresses: dict[str, list] = {}
        with throwaway_media():
            scaled = {name for name, seed in seeds.SEEDS.items() if seed.at_scale is not None}
            for seed, owner in seeds.each_built([*sorted(set(seeds.SEEDS) - scaled), "held-run-asked"]):
                if of := compared.get(seed):
                    addresses.setdefault(of, []).append(_ids())
                    if of == seed and len(addresses[of]) > 1:
                        continue
                holds(seed, owner)
                for claim in alone.get(seed, ()):
                    with self.subTest(claim.__name__):
                        claim(owner)
            for seed in sorted(scaled):
                with thrown_away():
                    seeds.plant(seed, owner := example_owner(), 0.1)
                    holds(seed, owner)
        # Every workflow, named or not, has an example its filing is held on.
        self.assertEqual({spec.name for spec in declared()}, filed_flat)
        self.assertTrue(sum(pressed), "no page a step names drew a press")
        self.assertTrue(addresses["held-run-asked"][0]["control_plane.ApprovalRequest", "id"])
        for built, (first, again) in addresses.items():
            with self.subTest("each record's address", built=built):
                self.assertEqual(first, again)

    def a_container_is_offered_fix_exactly_where_hq_can_propose_it(self, _owner):
        """A Fix whose change no adopted playbook applies is held by the step that adopts one."""

        def offered() -> set:
            found = set()
            # One page offers all these controls from the same readings.
            with projection_scope():
                for item in containers():
                    for check in STANDARD:
                        with self.subTest(container=item.address, check=check.id):
                            fixes = [
                                each for each in help_for(item, check).fixes if getattr(each, "capability", "") == FIX
                            ]
                            try:
                                proposal_of(item, check.id)
                            except PolicyError, RecordNotFound:
                                self.assertEqual(fixes, [])
                                continue
                            self.assertTrue(fixes)
                            said = refusal(fixes[0].capability, fixes[0].target)
                            found.add(said and said.said)
            return found

        self.assertEqual(offered(), {None})
        with mock.patch.object(app_release_runs, "operation_registry", return_value={}):
            self.assertEqual(offered(), {NO_PLAYBOOK})

    def an_approval_without_the_setup_it_names_is_stale(self, _owner):
        """Without it, its approval would release the app at once, which nobody read."""

        held = ApprovalRequest.objects.get(capability=APPROVE)
        left = {name: each for name, each in operation_registry().items() if name != HOST_APPLY}
        with mock.patch.object(app_release_runs, "operation_registry", return_value=left):
            self.assertEqual(decided(held), ApprovalRequest.State.STALE)

    def a_commit_is_said_ahead_of_its_setup_only_while_hq_knows_the_machine_lacks_it(self, _owner):
        setups = OperationRequest.objects.filter(resource__key__endswith="host_apply")
        applied, previewed = setups.exclude(input__has_key="check"), setups.filter(input__check=True)
        in_sync = {"host.recap": [{"host": MACHINE, "ok": 40, "changed": 0, "unreachable": 0, "failed": 0}]}
        at = {"revision": NEWEST_HEAD}

        def said():
            return "setup not applied" in str(reached(app_updates()[0].containers))

        self.assertTrue(said())
        for why, change in {
            "a later run of the setup applied it, on another machine too": lambda: previewed.update(
                input={**applied.get().input, "parameters": at, "hosts": [MACHINE, "other.example.com"]}
            ),
            "a preview found nothing to change": lambda: previewed.update(
                result={"stated": {"readings": {MACHINE: in_sync}}}
            ),
            "the setup never ran there": applied.delete,
            "its last apply is older than the history read": lambda: applied.update(
                input={**applied.get().input, "parameters": {"revision": "0" * 40}}
            ),
            "its parent was never scanned": SourceProposal.objects.filter(revision=EARLIER_HEAD).delete,
        }.items():
            with self.subTest(why), thrown_away():
                change()
                self.assertFalse(said())
        self.assertTrue(said())

    def only_a_setup_whose_paths_take_a_file_of_the_apps_folders_releases_them(self, _owner):
        setup = operation_registry()[HOST_APPLY]
        for paths, releases in ((setup.paths, True), (("**",), True), ((SETUP_ROLE,), False)):
            with self.subTest(paths):
                found = app_release_runs.release_of(setup.model_copy(update={"paths": paths}), NEWEST_HEAD)
                self.assertEqual(bool(found), releases)

    def a_run_waiting_on_a_silent_playbook_worker_is_kept_on_the_dashboard(self, owner):
        """The run's wait quotes how long the worker has been silent, kept as
        the moment it was, so the dashboard derived around it is stored."""

        self.client.force_login(owner)
        first = self.client.get(reverse("dashboard"))
        with derivations.counting() as (ran, _served):
            again = self.client.get(reverse("dashboard"))
        self.assertEqual((first.status_code, again.status_code, dict(ran)), (200, 200, {}))

    def a_reader_who_sees_no_machine_is_offered_no_restart(self, owner):
        name = next(
            capability_name(each.id) for each in operation_registry().values() if "reboot-pending" in each.fixes
        )
        with projection_scope():
            self.assertTrue(RESTART.offers(name, web_principal(owner)))
            self.assertEqual(dict(RESTART.offers(name, web_principal(person()))), {})

    def every_surface_agrees_on_what_its_reader_dismissed(self, owner):
        """Work that ended is gone from every page and read once dismissed; an
        open problem is told as dismissed in Notifications, which brings it back,
        and still stands on its record's page and Findings, never to be
        dismissed twice."""

        reader, client = web_principal(owner), Client()
        client.force_login(owner)
        with projection_scope():
            told = {item["key"]: item for item in readable_notifications(reader)}
            (update,) = [each for each in instances().values() if each.spec.name == UPDATE_FLOW.name]
            moved = [place.url for place in carried(update.row).on]
        marked = set(DismissedNotification.objects.values_list("key", flat=True))
        still = {key: told[key] for key in marked if key in told}
        self.assertEqual({item["rule"] for item in still.values()}, set(seeded_updates.DISMISSED))
        (over,) = marked - set(still)
        for name in ("notifications", "dashboard"):
            read = list_resource(name, {"limit": 100}, principal=reader, fields=["key", "dismissed"])
            self.assertEqual({item["key"] for item in read["items"] if item["dismissed"]}, set(still), name)
            self.assertNotIn(over, {item["key"] for item in read["items"]}, name)

        restore, about = (
            reverse("notifications_restore"),
            {key: item["subject"]["url"] for key, item in still.items()},
        )
        notified, findings = reverse("notifications"), reverse("control_plane:findings")
        for url in {*about.values(), *moved, notified, findings, "/"}:
            page = client.get(url)
            rows = {row.attrs.get("id", "").removeprefix("problem-") for row in select(page, "data-notification-row")}
            with self.subTest(page=url):
                self.assertNotIn(item_anchor(over), rows)
                for key, item in still.items():
                    if url in (about[key], notified, findings, "/"):
                        self.assertEqual(item_anchor(key) in rows, url != "/")
                    presses = {press.attrs["formaction"] for press in select(page, "value", row_value(item))}
                    self.assertEqual(presses, {restore} if url == notified else set())

    def filing_costs_the_same_however_many_are_open(self, spec, key):
        """Work filed under ``key`` reads as many rows, and it and its instance
        read back derive as many subjects, whatever else was filed."""

        def cost() -> tuple[int, int]:
            read, made, loaded = Counter(), SequenceSpec._made, WorkflowInstance.from_db

            def subject(*args):
                read["subjects"] += 1
                return made(*args)

            def row(_cls, *args, **kwargs):
                read["rows"] += 1
                return loaded(*args, **kwargs)

            with (
                thrown_away(),
                projection_scope(apart=True),
                mock.patch.object(SequenceSpec, "_made", subject),
                mock.patch.object(WorkflowInstance, "from_db", classmethod(row)),
            ):
                opened(spec.flow(key), OperationRequest(title="Example"), "")
                rows = read["rows"]
                spec.live(open_row(spec.name, key))
            return rows, read["subjects"]

        def beside(numbers: range) -> tuple[int, int]:
            """The cost once others of the workflow stand, open and ended, by ``numbers``."""

            for ended, how in ((None, None), (timezone.now(), WorkflowEnd.DONE)):
                WorkflowInstance.objects.bulk_create(
                    WorkflowInstance(workflow=spec.name, key=f"{key}-{n}", ended_at=ended, ended_as=how)
                    for n in numbers
                )
            return cost()

        with thrown_away():
            # An example may stand beside no other, and filing may read the one before it.
            few = beside(range(1))
            self.assertEqual(beside(range(1, 20)), few, spec.name)

    def presses_rest_where_they_did_what_they_asked(self, seed, owner, pages) -> int:
        def signed_in():
            client = Client()
            client.force_login(owner)
            return client

        reader = signed_in()
        drawn = {}
        for address in pages:
            page = reader.get(address, follow=True)
            with self.subTest(seed=seed, page=address):
                self.assertEqual(page.status_code, 200)
            drawn[address] = (page.content.decode(),)
        walk = estate_pages.press_each(drawn, signed_in)
        with self.subTest(seed=seed):
            self.assertEqual(walk.wrong, {})
        return walk.pressed


def listed(name):
    """The way of the instance ``name`` names, among those Notifications lists."""

    return instances()[name].sequence


def _ids() -> dict[tuple[str, str], set]:
    """Every id an address can hold, by the model and field that keeps it."""

    return {
        (model._meta.label, field.name): set(model.objects.values_list(field.attname, flat=True))
        for model in apps.get_models()
        for field in model._meta.concrete_fields
        if isinstance(field, UUIDField)
    }


def _with_demo(seed) -> tuple:
    """A synthetic extension whose demo runs ``seed``."""

    manifest, integration = plugin_testing.sibling(identifier="example.demo", name="Demo")
    return manifest, replace(integration, demo_seed=seed)


def _project() -> Project:
    return Project.objects.create(name="Example demo", slug="example-demo")


@tag("walk")
class DemoTests(TestCase):
    def setUp(self):
        # A demo is written beside the estate, whatever the estate holds, so none is built.
        self.enterContext(mock.patch.object(seeds.example_estate, "build"))
        beside = seeds.Seed(lambda _owner: None, onto=seeds.ESTATE)
        self.enterContext(mock.patch.dict(seeds.SEEDS, {"example-set": beside}))
        self.enterContext(throwaway_media())

    def test_a_record_a_demo_made_by_hand_is_the_owners_in_the_browser_when_it_says(self):
        made = timezone.now() - timedelta(days=35)

        def seed(_owner):
            with seeds.seeded_by_hand(reverse("projects:create"), at=made):
                _project()

        with plugin_testing.installed(_with_demo(seed)), seeds.built("example-set") as owner:
            (event,) = AuditLog.objects.filter(
                object_type="Project", object_id=str(Project.objects.get(slug="example-demo").pk)
            )

        self.assertEqual(
            (event.user, event.interface, event.metadata["operation"], event.created_at),
            (owner, WEB_INTERFACE, "projects:create", made),
        )

    def test_a_record_a_demo_writes_says_how_it_was_made_and_only_a_demo_says_by_hand(self):
        with (
            self.assertRaisesMessage(seeds.SeedRefused, "Only an extension's demo"),
            seeds.seeded_by_hand(reverse("projects:create"), at=timezone.now()),
        ):
            _project()

        self.assertFalse(Project.objects.exists())

        with (
            plugin_testing.installed(_with_demo(lambda _owner: _project())),
            self.assertRaises(Unattributed),
            seeds.built("example-set"),
        ):
            pass

    def test_a_deployments_process_writes_no_demo_even_into_a_new_database(self):
        outside_a_run = {name: value for name, value in os.environ.items() if name != sandbox.RUN}
        with (
            mock.patch.dict(os.environ, outside_a_run, clear=True),
            plugin_testing.installed(_with_demo(lambda _owner: self.fail("a demo was written"))),
            override_settings(DEBUG=False),
            self.assertRaisesMessage(seeds.SeedRefused, "development server or a test run"),
        ):
            seeds.plant("showcase", example_owner())

        self.assertEqual(seeds.records_held(), {})
