"""What changed, when, and what happened near it: one history, on the audit log."""

from datetime import timedelta
from uuid import uuid7

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.markup_testing import text
from hq.platform.core import append_only, seeds
from hq.platform.core.bindings import operation_context
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, operator

from ..conditions import held_since, stamped
from ..controller import _automatic_reconcile
from ..entity_links import entity_link
from ..history import chain, entries, heads, moments
from ..instances import workflow_of
from ..inventory import READING_AUDIT_TYPE, record_inventory
from ..topology_facts import add_observed_facts


def dns(content="192.0.2.10", name="app.example.com"):
    return {
        "zone": "example.com",
        "name": name,
        "record_type": "A",
        "content": content,
        "proxied": False,
        "ttl": 1,
        "connection_ref": "example-dns",
    }


def sweep(*records):
    record_inventory({"cloudflare.dns_record": {"ok": True, "records": list(records)}})


def readings():
    return list(AuditLog.objects.filter(object_type=READING_AUDIT_TYPE).values_list("message", flat=True))


def stored(now, url="https://github.com/example/app/actions/runs/1"):
    """A deploy merged a day ago that went live an hour before ``now``, and a container started an hour before that, as sweeps read them."""

    deploy = {
        "environment": "production",
        "sha": "abc1234def",
        "created_at": (now - timedelta(days=1)).isoformat(),
        "state": "success",
        "state_at": (now - timedelta(hours=1)).isoformat(),
        "url": url,
    }
    started = (now - timedelta(hours=2)).isoformat()
    for kind, record in {
        "github.repository": {
            "repository": "example/app",
            "connection_ref": "example-github",
            "deployments": [deploy],
        },
        "portainer.runtime": {
            "container": "app",
            "host": "example-box",
            "connection_ref": "example-portainer",
            "started_at": started,
        },
    }.items():
        ProviderInventory.objects.create(kind=kind, observed_at=now, records=[record])


class ConditionTests(TestCase):
    def test_a_condition_keeps_when_it_began_until_it_stops_holding(self):
        start = timezone.now() - timedelta(days=2)
        first = stamped([], [{"type": "Drifted", "status": True, "message": "one"}], now=start)
        again = stamped(first, [{"type": "Drifted", "status": True, "message": "two"}])
        ready = stamped(again, [{"type": "Ready", "status": True}])
        back = stamped(ready, [{"type": "Drifted", "status": True}])

        self.assertEqual(held_since(again, "Drifted"), start)
        self.assertIsNone(held_since(ready, "Drifted"))
        self.assertGreater(held_since(back, "Drifted"), start)

    def test_a_reconcile_is_keyed_on_the_problems_that_hold(self):
        def keyed(*conditions):
            resource = ManagedResource(kind="example", generation=1, observed_generation=1, conditions=list(conditions))
            return _automatic_reconcile(resource, {})[2]

        drifted = {"type": "Drifted", "status": True, "message": "Port is 8080."}
        stopped = {"type": "Degraded", "status": False, "message": "It answered 503."}

        self.assertEqual(keyed(drifted, stopped), keyed(drifted))
        self.assertEqual(keyed(stopped), "")


class MomentTests(TestCase):
    def test_only_a_record_that_changed_between_two_reads_is_a_moment(self):
        sweep(dns())
        sweep(dns())
        record_inventory({"cloudflare.dns_record": {"ok": False, "records": [], "error": "refused"}})
        self.assertEqual(readings(), [])

        sweep(dns())
        sweep(dns(content="192.0.2.99"), dns(name="new.example.com"))

        (reading,) = readings()
        self.assertIn("app.example.com at 192.0.2.10 removed", reading)
        self.assertIn("new.example.com", reading)
        self.assertNotIn(AuditLog.objects.get(object_type=READING_AUDIT_TYPE).object_repr, reading)

    def test_what_a_thing_reports_of_itself_is_no_moment(self):
        """A unit of HQ's that fails, and a service of the machine's own, read
        only while it fails, so it reads as removed once it is well."""

        unit = {"load": "loaded", "file_state": "static", "sub": "dead", "read_at": "2026-12-01T11:00:00Z"}
        ours = {**unit, "unit": "severino-hq-glance.service", "active": "inactive", "result": "success"}
        failed = {**unit, "unit": "example-sync.service", "active": "failed", "result": "exit-code", "foreign": True}
        for records in ([ours], [ours, failed], [ours], [{**ours, "active": "failed"}], [ours]):
            record_inventory({"host.unit": {"ok": True, "records": records}})
        self.assertEqual(readings(), [])

        record_inventory({"host.unit": {"ok": True, "records": []}})
        self.assertEqual(len(readings()), 1)

    def test_a_deploy_links_only_a_web_address_its_reading_gave(self):
        now = timezone.now()
        stored(now, url="javascript:alert(1)")

        (deploy, container) = moments(since=now - timedelta(days=1))

        self.assertEqual((deploy.url, deploy.page), ("", ""))
        # A start leads to the container: its row on its machine's page.
        self.assertEqual(container.url, "/infrastructure/machines/example-box/#container-app")

    def test_a_drift_says_when_it_was_first_seen_and_what_happened_nearest_then(self):
        now = timezone.now()
        stored(now)
        drifted = [{"type": "Drifted", "status": True, "message": "differs"}]
        resource = declare(
            "example-record",
            "cloudflare.dns_record",
            conditions=stamped([], drifted, now=now - timedelta(hours=1, minutes=10)),
        )

        facts = dict(add_observed_facts((resource,)))[f"resource:{resource.key}"]

        self.assertIn("drift-since", [key for key, _value in facts])
        self.assertIn("abc1234", next(value for key, value in facts if key == "drift-near"))


def event(action="created", *, ago, repr_="", type_="Container", message="", **extra):
    return AuditLog.objects.create(
        action=action,
        object_type=type_,
        object_repr=repr_,
        message=message,
        created_at=timezone.now() - ago,
        **extra,
    )


class AuditHistoryPageTests(TestCase):
    """The audit log is the one history: what HQ did, and what changed outside it."""

    url = staticmethod(lambda: reverse("core:audit_list"))

    def setUp(self):
        self.now = timezone.now()
        operator(self.client)
        # The page is read from an empty log, so the sign-in that made the
        # reader is cleared as a flush would, with the guard lifted.
        with append_only.lifted():
            AuditLog.objects.all().delete()

    def rows(self, **params):
        return list(self.client.get(self.url(), params).context["object_list"])

    def test_everything_is_on_one_line_newest_first_and_each_source_filters_to_itself(self):
        stored(self.now)
        event("updated", ago=timedelta(minutes=30), repr_="example-record", type_="DNS record")
        event("observed", ago=timedelta(hours=3), type_=READING_AUDIT_TYPE, message="changed")

        def sources(**params):
            return [row.moment.source if row.moment else row.event.object_type for row in self.rows(**params)]

        self.assertEqual(sources(), ["DNS record", "Deploy", "Container", READING_AUDIT_TYPE])
        for source, held in (
            ("hq", "DNS record"),
            ("outside", READING_AUDIT_TYPE),
            ("deploy", "Deploy"),
            ("container", "Container"),
        ):
            with self.subTest(source=source):
                self.assertEqual(sources(source=source), [held])
        page = self.client.get(self.url()).content.decode()
        self.assertIn("Deployed abc1234 to production", page)
        self.assertIn('href="https://github.com/example/app/actions/runs/1"', page)

    def test_an_operation_is_one_line_with_its_records_beneath_it(self):
        for index in range(14):
            event(ago=timedelta(minutes=10, seconds=index * 20), repr_=f"container-{index}", operation_id="sweep")
        for index in range(3):
            event("updated", ago=timedelta(hours=2, seconds=index), repr_=f"record-{index}", type_="DNS record")
        event(ago=timedelta(days=1), repr_="lonely")

        found = [row for row in self.rows() if not row.under]
        page = self.client.get(self.url()).content.decode()

        # Rows of no operation are each an event of their own.
        self.assertEqual([row.total or len(row.events) for row in found], [14, 1, 1, 1, 1])
        # Every one it changed is counted, and the newest are listed beneath it.
        self.assertIn("14 containers", text(page))
        for record in found[0].items:
            self.assertIn(reverse("core:audit_detail", args=[record.pk]), page)

    def test_what_an_operation_changed_is_counted_in_the_plural_its_type_has(self):
        for operation, type_ in (("a", "Calendar entry"), ("b", "ProviderInventory")):
            for index in range(2):
                event(ago=timedelta(seconds=index), repr_=f"{operation}-{index}", type_=type_, operation_id=operation)

        page = text(self.client.get(self.url()))

        self.assertIn("2 calendar entries", page)
        # A model that declares its plural is counted in it.
        self.assertIn("2 provider inventories", page)

    def test_an_action_filter_lists_rows_one_by_one(self):
        stored(self.now)
        for index in range(3):
            event(ago=timedelta(minutes=index), repr_=f"container-{index}", operation_id="sweep")

        self.assertEqual([len(row.events) for row in self.rows(action="created")], [1, 1, 1])

    def test_a_moment_lands_on_the_one_page_its_time_falls_on(self):
        stored(self.now)
        for index in range(60):
            event(ago=timedelta(minutes=30 + index * 6), repr_=f"r{index}", type_=f"Type{index}")

        first, second = self.rows(), self.rows(page="2")
        moments_on = [[row.moment.source for row in rows if row.moment] for rows in (first, second)]

        self.assertEqual(moments_on, [["Deploy", "Container"], []])


class StepPageTests(TestCase):
    def test_a_declaration_is_named_by_what_it_stands_for_and_opens_its_own_page(self):
        declared = uuid7().hex
        with operation_context(interface="web", actor="owner", operation="example.declare", operation_id=declared):
            declare("example-rewrite", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

        (line,) = chain(declared)
        self.assertEqual(line.opens, reverse("control_plane:detail", kwargs={"key": "example-rewrite"}))
        self.assertEqual(line.title, entity_link("resource", "example-rewrite").label)
        self.assertNotIn("example-rewrite", line.title)


class FiledWorkTests(TestCase):
    """What the log says of work filed in a workflow leads to that workflow's page."""

    def test_each_entry_of_filed_work_opens_its_workflow(self):
        with throwaway_media(), seeds.built("showcase"):
            filed = {
                str(work.pk): workflow_of(work).url
                for model in (ApprovalRequest, OperationRequest)
                for work in model.objects.exclude(instance=None)
            }
            rows = AuditLog.objects.all()
            steps = [step for line in entries(list(heads(rows)), within=rows) for step in line.steps or (line,)]
            told = {
                (name, step.url)
                for step in steps
                for row in step.events
                for name in filed.keys() & {row.object_id, row.operation_id}
            }

        self.assertTrue(told)
        self.assertEqual(told, {(name, filed[name]) for name, _url in told})
