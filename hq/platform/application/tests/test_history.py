"""What changed, when, and what happened near it: one history, on the audit log."""

from datetime import timedelta
from uuid import uuid7

from django.test import TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.markup_testing import text
from hq.platform.core import append_only, seeds
from hq.platform.core.bindings import operation_context
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, operator
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow, distinct

from ..conditions import held_since, stamped
from ..entity_links import entity_link
from ..history import chain, entries, heads, moments, near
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


class ConditionTests(TestCase):
    def test_a_condition_keeps_when_it_began_while_it_holds_the_same_way(self):
        start = timezone.now() - timedelta(days=2)
        first = stamped([], [{"type": "Drifted", "status": True, "message": "one"}], now=start)
        again = stamped(first, [{"type": "Drifted", "status": True, "message": "two"}])

        self.assertEqual(held_since(again, "Drifted"), start)

    def test_a_condition_that_stops_and_returns_starts_again(self):
        start = timezone.now() - timedelta(days=2)
        drifted = stamped([], [{"type": "Drifted", "status": True}], now=start)
        ready = stamped(drifted, [{"type": "Ready", "status": True}])
        back = stamped(ready, [{"type": "Drifted", "status": True}])

        self.assertGreater(held_since(back, "Drifted"), start)
        self.assertIsNone(held_since(ready, "Drifted"))

    def test_a_reconcile_is_keyed_on_the_problems_that_hold(self):
        from ..controller import _automatic_reconcile

        def keyed(*conditions):
            resource = ManagedResource(kind="example", generation=1, observed_generation=1, conditions=list(conditions))
            return _automatic_reconcile(resource)[2]

        drifted = {"type": "Drifted", "status": True, "message": "Port is 8080."}
        stopped = {"type": "Degraded", "status": False, "message": "It answered 503."}

        self.assertEqual(keyed(drifted, stopped), keyed(drifted))
        self.assertEqual(keyed(stopped), "")


class ReadingChangeTests(TestCase):
    def test_a_record_that_changed_between_sweeps_is_a_moment(self):
        sweep(dns())
        sweep(dns(content="192.0.2.99"), dns(name="new.example.com"))

        (reading,) = readings()
        self.assertIn("2 records new or changed", reading)
        self.assertIn("1 record gone", reading)

    def test_the_first_sweep_and_an_identical_one_are_not(self):
        sweep(dns())
        sweep(dns())

        self.assertEqual(readings(), [])

    def test_a_failed_read_is_not_a_change(self):
        sweep(dns())
        record_inventory({"cloudflare.dns_record": {"ok": False, "records": [], "error": "refused"}})

        self.assertEqual(readings(), [])


class HistoryTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        ProviderInventory.objects.create(
            kind="github.repository",
            observed_at=self.now,
            records=[
                {
                    "repository": "example/app",
                    "connection_ref": "example-github",
                    "deployments": [
                        {
                            "environment": "production",
                            "sha": "abc1234def",
                            "created_at": (self.now - timedelta(hours=1)).isoformat(),
                            "url": "https://github.com/example/app/actions/runs/1",
                        },
                    ],
                }
            ],
        )
        ProviderInventory.objects.create(
            kind="portainer.runtime",
            observed_at=self.now,
            records=[
                {
                    "container": "app",
                    "host": "example-box",
                    "connection_ref": "example-portainer",
                    "started_at": (self.now - timedelta(hours=2)).isoformat(),
                }
            ],
        )

    def test_deploys_starts_and_changes_are_one_line_newest_first(self):
        found = moments(since=self.now - timedelta(days=1))

        self.assertEqual([item.source for item in found], ["Deploy", "Container"])
        self.assertIn("abc1234", found[0].title)
        self.assertIn("production", found[0].title)
        self.assertIn("example-box", found[1].title)
        # A start leads to the container: its row on its machine's page.
        self.assertEqual(found[1].url, "/infrastructure/machines/example-box/#container-app")
        self.assertFalse(found[1].external)

    def test_a_deploy_links_only_a_web_address_its_reading_gave(self):
        inventory = ProviderInventory.objects.get(kind="github.repository")
        inventory.records[0]["deployments"][0]["url"] = "javascript:alert(1)"
        inventory.save()

        (deploy,) = [item for item in moments(since=self.now - timedelta(days=1)) if item.source == "Deploy"]

        self.assertEqual((deploy.url, deploy.page), ("", ""))

    def test_near_is_what_happened_closest_to_the_moment(self):
        (closest, *_rest) = near(self.now - timedelta(hours=2, minutes=5))

        self.assertEqual(closest.source, "Container")

    def test_a_drift_says_when_it_was_first_seen_and_what_happened_near_then(self):
        resource = declare(
            "example-record",
            "cloudflare.dns_record",
            conditions=stamped(
                [],
                [{"type": "Drifted", "status": True, "message": "differs"}],
                now=self.now - timedelta(hours=1, minutes=10),
            ),
        )

        facts = dict(add_observed_facts((resource,))).get(f"resource:{resource.key}", ())

        self.assertIn("drift-since", [key for key, _value in facts])
        near_then = [value for key, value in facts if key == "drift-near"]
        self.assertIn("abc1234", near_then[0])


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

    def stored(self):
        ProviderInventory.objects.create(
            kind="github.repository",
            observed_at=self.now,
            records=[
                {
                    "repository": "example/app",
                    "connection_ref": "example-github",
                    "deployments": [
                        {
                            "environment": "production",
                            "sha": "abc1234def",
                            "created_at": (self.now - timedelta(hours=1)).isoformat(),
                            "url": "https://github.com/example/app/actions/runs/1",
                        },
                    ],
                }
            ],
        )
        ProviderInventory.objects.create(
            kind="portainer.runtime",
            observed_at=self.now,
            records=[
                {
                    "container": "app",
                    "host": "example-box",
                    "connection_ref": "example-portainer",
                    "started_at": (self.now - timedelta(hours=2)).isoformat(),
                }
            ],
        )

    def rows(self, **params):
        return list(self.client.get(self.url(), params).context["object_list"])

    def test_an_empty_log_says_so(self):
        response = self.client.get(self.url())

        self.assertEqual(list(response.context["object_list"]), [])
        self.assertContains(response, "data-empty-state")

    def test_everything_is_on_one_line_newest_first(self):
        self.stored()
        event("updated", ago=timedelta(minutes=30), repr_="example-record", type_="DNS record")
        event(
            "observed",
            ago=timedelta(hours=3),
            type_=READING_AUDIT_TYPE,
            message="Public DNS record changed: 1 record gone",
        )

        found = self.rows()

        self.assertEqual(
            [row.moment.source if row.moment else row.event.object_type for row in found],
            ["DNS record", "Deploy", "Container", READING_AUDIT_TYPE],
        )
        page = self.client.get(self.url()).content.decode()
        self.assertIn("Deployed abc1234 to production", page)
        self.assertIn('href="https://github.com/example/app/actions/runs/1"', page)
        self.assertIn(reverse("core:audit_detail", args=[found[0].event.pk]), page)

    def test_each_source_filters_to_itself(self):
        self.stored()
        event("updated", ago=timedelta(minutes=30), repr_="example-record", type_="DNS record")
        event("observed", ago=timedelta(hours=3), type_=READING_AUDIT_TYPE, message="changed")

        def sources(value):
            return [row.moment.source if row.moment else row.event.object_type for row in self.rows(source=value)]

        self.assertEqual(sources("hq"), ["DNS record"])
        self.assertEqual(sources("outside"), [READING_AUDIT_TYPE])
        self.assertEqual(sources("deploy"), ["Deploy"])
        self.assertEqual(sources("container"), ["Container"])
        self.assertContains(self.client.get(self.url()), 'value="outside"')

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
        """Not the label with an "s": that read "2 calendar entrys"."""

        for index in range(2):
            event(
                ago=timedelta(minutes=10, seconds=index),
                repr_=f"entry-{index}",
                type_="Calendar entry",
                operation_id="a",
            )
        for index in range(2):
            event(
                "updated",
                ago=timedelta(hours=2, seconds=index),
                repr_=f"s-{index}",
                type_="ProviderInventory",
                operation_id="b",
            )

        page = text(self.client.get(self.url()).content.decode())

        self.assertIn("2 calendar entries", page)
        # A model that declares its plural is counted in it.
        self.assertIn("2 provider inventories", page)

    def test_a_search_or_the_approval_queue_lists_rows_one_by_one(self):
        self.stored()
        for index in range(3):
            event(ago=timedelta(minutes=index), repr_=f"container-{index}", operation_id="sweep")

        self.assertEqual([len(row.events) for row in self.rows(action="created")], [1, 1, 1])
        self.assertEqual(self.rows(awaiting="1"), [])

    def test_a_moment_lands_on_the_one_page_its_time_falls_on(self):
        self.stored()
        for index in range(60):
            event(ago=timedelta(minutes=30 + index * 6), repr_=f"r{index}", type_=f"Type{index}")

        first, second = self.rows(), self.rows(page="2")
        moments_on = [[row.moment.source for row in rows if row.moment] for rows in (first, second)]

        self.assertEqual(moments_on, [["Deploy", "Container"], []])

    def test_the_page_costs_the_same_queries_however_much_history_there_is(self):
        self.stored()

        def arrange(count):
            for index in range(AuditLog.objects.count(), count):
                event(ago=timedelta(minutes=index), repr_=f"entry-{index}", type_=f"Kind{index}")

        def draw(_count):
            response = self.client.get(self.url())
            self.assertEqual(response.status_code, 200)
            return response

        # A page holds fifty, so fifty is the most a page can prove it drew.
        assert_cost_does_not_grow(
            self,
            sizes=(5, 50),
            arrange=arrange,
            draw=draw,
            rows=distinct(r"\bentry-\d+\b"),
        )


class StepPageTests(TestCase):
    """A step opens the page of the kind of record its model says it is about."""

    def test_a_declaration_opens_its_own(self):
        declared = uuid7().hex
        with operation_context(interface="web", actor="owner", operation="example.declare", operation_id=declared):
            declare("example-web", "example.record")

        self.assertEqual(
            [line.opens for line in chain(declared)],
            [reverse("control_plane:detail", kwargs={"key": "example-web"})],
        )

    def test_a_declaration_is_named_by_what_it_stands_for(self):
        declared = uuid7().hex
        with operation_context(interface="web", actor="owner", operation="example.declare", operation_id=declared):
            declare("example-rewrite", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

        (line,) = chain(declared)
        self.assertEqual(line.title, entity_link("resource", "example-rewrite").label)
        self.assertNotIn("example-rewrite", line.title)


class FiledWorkTests(TestCase):
    """What the log says of work filed in a workflow leads to that workflow's page."""

    def test_each_entry_of_filed_work_opens_its_workflow(self):
        from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

        from ..instances import workflow_of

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


class NoSecondHistoryTests(TestCase):
    def test_the_audit_log_is_the_only_timeline(self):
        operator(self.client)

        self.assertEqual(self.client.get("/infrastructure/timeline/").status_code, 404)
        with self.assertRaises(NoReverseMatch):
            reverse("control_plane:timeline")
        self.assertContains(self.client.get(reverse("control_plane:findings")), reverse("core:audit_list"))
