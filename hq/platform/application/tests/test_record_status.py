"""A record has one name, one status line, and a history of what changed."""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.github import CURRENT, KIND
from hq.platform.application.markup_testing import all_elements, select, texts
from hq.platform.core.bindings import operation_context
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, managing_everything, operator
from hq_sdk.testing import plain

from ..entity_links import entity_link, record_name
from ..infrastructure import ResourceState, resource_health
from ..inventory import confirm_observed
from ..projection import projection_scope
from ..resource_context import record_status
from ..resource_operations import end, resource_history, serialize_operation
from .inventory_records import kind_read

READY = [{"type": "Ready", "status": True, "reason": "Observed", "message": "Matches HQ's config."}]


def rewrite(key: str = "app-dns", domain: str = "app.example.com", **fields) -> ManagedResource:
    return ManagedResource.objects.create(
        key=key,
        kind="adguard.rewrite",
        spec={"domain": domain, "answer": "192.0.2.10"},
        **{"generation": 1, "observed_generation": 1, **fields},
    )


class RecordNameTests(TestCase):
    def test_a_record_is_named_by_what_it_stands_for(self):
        for kind, spec, name in (
            ("adguard.rewrite", {"domain": "app.example.com", "answer": "192.0.2.10"}, "app.example.com at 192.0.2.10"),
            (
                "cloudflare.dns_record",
                {"zone": "example.com", "name": "www.example.com", "record_type": "A", "content": "203.0.113.10"},
                "www.example.com at 203.0.113.10",
            ),
            (
                "cloudflare.dns_record",
                {"zone": "example.com", "name": "example.com", "record_type": "TXT", "content": "v=spf1 -all"},
                "example.com TXT",
            ),
            ("cloudflare.zone", {"zone": "example.com"}, "example.com"),
            ("portainer.container", {"host": "lab-1", "name": "web"}, "web"),
            # A certificate is known by its declared name, never the names it covers.
            (
                "tls.certificate",
                {"certificate_name": "example", "domains": ["*.example.com", "example.com"]},
                "example",
            ),
            # A unit named for a path is said with its escapes read back.
            ("host.unit", {"unit": "run-example\\x2dsecrets.mount"}, "run-example-secrets.mount"),
            # What cannot be read keeps its key.
            ("cloudflare.zone", {"zone": []}, "the-key"),
            ("unknown.kind", {}, "the-key"),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(record_name(kind, spec, "the-key"), name)

    def test_the_link_builder_shows_the_name_and_keeps_the_key(self):
        rewrite()

        with projection_scope():
            first = entity_link("resource", "app-dns")
            with self.assertNumQueries(0):
                again = entity_link("resource", "app-dns")

        self.assertEqual(first.label, "app.example.com at 192.0.2.10")
        self.assertEqual((first.identity, first.title), ("app-dns", "app-dns"))
        self.assertEqual(first.url, reverse("control_plane:detail", args=["app-dns"]))
        self.assertEqual(again, first)


class RecordPageTests(TestCase):
    def setUp(self):
        managing_everything()
        # A wildcard is no one service's, so its record keeps a page of its own.
        rewrite(domain="*.app.example.com", conditions=READY, last_observed_at=timezone.now())
        operator(self.client)

    def test_a_setting_its_name_or_its_readout_states_is_said_once(self):
        spec = {"zone": "example.com", "name": "*.www.example.com", "record_type": "A", "content": "203.0.113.10"}
        declare("www-dns", "cloudflare.dns_record", spec)

        whole = self.client.get(reverse("control_plane:detail", args=["app-dns"]))
        response = self.client.get(reverse("control_plane:detail", args=["www-dns"]))

        self.assertNotContains(whole, "Other settings")
        # The readout says "A 203.0.113.10"; no setting says the address again.
        self.assertEqual(len([value for value in texts(response, "dd") if "203.0.113.10" in value]), 1)

    def test_what_each_state_means_is_said_beside_it_in_its_tone(self):
        """What a state adds is its own, so it stands under the title
        with the state and reads as waiting or wrong as the state does. A
        working record's state stands alone."""

        now = timezone.now()
        drift = [{"type": "Drifted", "status": True, "reason": "Drifted", "message": "Points at 192.0.2.99."}]
        fault = [{"type": "Degraded", "status": True, "reason": "Unreachable", "message": "AdGuard answered 502."}]
        # Its kind was last read two days ago, longer than a reading stays current.
        kind_read("adguard.rewrite", now - timedelta(days=2))
        for index, (state, fields) in enumerate(
            (
                ("unread", {"conditions": READY, "last_observed_at": now - timedelta(days=2)}),
                ("drifted", {"conditions": drift, "last_observed_at": now}),
                ("degraded", {"conditions": fault, "last_observed_at": now}),
                ("applying", {"generation": 2, "conditions": READY, "last_observed_at": now}),
                ("off", {"enabled": False, "conditions": READY, "last_observed_at": now}),
                ("unseen", {"conditions": READY, "last_observed_at": now - timedelta(days=14)}),
                ("unread", {"conditions": []}),
            )
        ):
            with self.subTest(state, index=index):
                record = ManagedResource.objects.create(
                    key=f"app-{state}-{index}",
                    kind="adguard.rewrite",
                    spec={"domain": f"*.{state}-{index}.example.com", "answer": "192.0.2.10"},
                    **{"generation": 1, "observed_generation": 1, **fields},
                )
                status = record_status(record)
                page = all_elements(self.client.get(reverse("control_plane:detail", args=[record.key])))
                (line,) = [element for element in page if element.attrs.get("data-record-status") == state]
                tones = {
                    element.words: {tone for tone in element.classes if tone.startswith("tone-")}
                    for element in page
                    if "toned" in element.classes and any(outer is line.ancestors[-1] for outer in element.ancestors)
                }

                self.assertEqual(ResourceState(resource_health(record)["state"]).tone, status.tone)
                self.assertTrue(tones.get(status.label))
                if status.detail:
                    self.assertEqual(tones.get(" ".join(status.detail.split())), tones[status.label])

    def test_a_row_about_its_own_service_shows_where_the_record_leads(self):
        from ..service_declarations import Claim

        with projection_scope():
            link = Claim("app-dns", "adguard.rewrite", {}).within_service

        self.assertEqual((link.label, link.identity), ("192.0.2.10", "app-dns"))

    def test_a_change_made_outside_hq_says_since_when_and_the_two_ways_out(self):
        since = (timezone.now() - timedelta(minutes=4)).isoformat()
        drifted = rewrite(
            "changed-dns",
            "changed.example.com",
            conditions=[
                {
                    "type": "Drifted",
                    "status": True,
                    "reason": "Drifted",
                    "since": since,
                    "message": "“Points at” is now 192.0.2.99. HQ set it to 192.0.2.10.",
                }
            ],
        )

        status = record_status(drifted)

        self.assertEqual((status.state, status.label), ("drifted", "Changed outside HQ"))
        self.assertEqual(status.since.isoformat(), since)
        self.assertEqual(status.detail, "“Points at” is now 192.0.2.99. HQ set it to 192.0.2.10.")


class ReportedFieldTests(TestCase):
    """A field holding the thing's own report is a problem in its words, never drift."""

    def setUp(self):
        managing_everything()
        self.spec = {
            "repository": "example/host",
            "branch": "main",
            "production": CURRENT,
        }
        self.resource = declare(
            "delivery",
            KIND,
            self.spec,
            generation=1,
            observed_generation=1,
            last_observed_at=timezone.now(),
            status={**self.spec, "extensions": []},
        )
        self.behind = (
            "example.alpha: bbbbbbb is pinned, production still runs aaaaaaa. "
            "Deploy run 9 finished without deploying it."
        )
        operator(self.client)

    def read(self, production: str) -> None:
        kind_read(KIND, timezone.now())
        confirm_observed({KIND: {"ok": True, "records": [{**self.spec, "production": production, "extensions": []}]}})
        self.resource.refresh_from_db()

    def test_what_it_reports_is_the_problem_in_its_own_words_and_nothing_offers_to_undo_it(self):
        self.read(self.behind)

        (condition,) = self.resource.conditions
        self.assertEqual((condition["type"], condition["reason"]), ("Degraded", "Reported"))
        self.assertEqual(condition["message"], self.behind)
        # Its state is what the same read said.
        self.assertEqual(self.resource.status["production"], self.behind)

        response = self.client.get(reverse("control_plane:detail", args=["delivery"]))
        self.assertEqual(len(select(response, "data-record-status")), 1)
        self.assertTrue(select(response, "data-record-status", "degraded"))
        self.assertIn("Deploy run 9 finished without deploying it.", plain(response.content))
        for dead_end in (
            "Keep the live version",
            "Apply HQ's config",
            "In sync",
            "Drift detected",
            "Changed outside HQ",
        ):
            self.assertNotContains(response, dead_end)
        self.assertIn("https://github.com/example/host/actions", response.content.decode())


class HistoryShowsChangesTests(TestCase):
    def setUp(self):
        self.resource = rewrite()
        self.at = timezone.now() - timedelta(hours=1)
        self.count = 0

    def ran(
        self,
        message: str,
        *,
        condition: str = "Ready",
        reason: str = "Reconciled",
        by: str = "controller",
        state: str = OperationRequest.State.SUCCEEDED,
    ) -> OperationRequest:
        self.count += 1
        actor = "example-controller" if by == "controller" else "operator"
        with operation_context(interface=by, actor=actor, operation="example.ask"):
            operation = OperationRequest.objects.create(
                resource=self.resource,
                action=OperationRequest.Action.RECONCILE,
                state=state,
                requested_actor=actor,
                requested_interface=by,
                idempotency_key=f"test:{self.count}",
                completed_at=self.at + timedelta(minutes=self.count),
                result={
                    "message": message,
                    "conditions": [{"type": condition, "status": True, "reason": reason, "message": message}],
                },
            )
        OperationRequest.objects.filter(pk=operation.pk).update(created_at=self.at + timedelta(minutes=self.count))
        return operation

    def listed(self) -> list[str]:
        return [summary["headline"] for summary in resource_history(self.resource)]

    def test_a_check_that_keeps_finding_the_same_thing_is_one_row_and_a_failure_or_an_ask_its_own(self):
        for _minute in range(30):
            self.ran("Unchanged.")
        self.ran("Not deployed.", condition="Degraded", reason="NotDelivered")
        for _minute in range(30):
            self.ran("Unchanged.")
        self.assertEqual(self.listed(), ["Unchanged.", "Not deployed.", "Unchanged."])

        OperationRequest.objects.all().delete()
        self.ran("Unchanged.")
        for _again in range(2):
            self.ran("Unchanged.", by="web")
        for _again in range(2):
            self.ran("It was refused.", state=OperationRequest.State.FAILED)
        self.assertEqual(len(self.listed()), 5)

    def test_a_run_that_found_a_problem_never_reads_as_done(self):
        self.ran("Deploy reported.", condition="Degraded", reason="NotDelivered")

        (summary,) = resource_history(self.resource)

        self.assertEqual((summary["tone"], summary["state_label"]), ("attention", "Problem found"))
        self.assertNotIn("guidance", summary)
        self.assertNotIn("No action is required", str(summary))

        # Its audit row says the same, and work that left all in place is done.
        for condition, says in (("Degraded", "Problem found"), ("Ready", "Done")):
            with self.subTest(condition=condition):
                operation = self.ran("Deploy reported.", condition=condition)
                end(operation, OperationRequest.State.SUCCEEDED, operation.result)
                row = AuditLog.objects.filter(object_id=str(operation.pk)).latest("pk")
                self.assertEqual(row.get_action_display(), says)

    def test_an_operations_answer_says_who_asked_as_its_audit_row_does(self):
        operation = self.ran("Unchanged.", by="mcp")
        OperationRequest.objects.filter(pk=operation.pk).update(requested_actor="a-copy", requested_interface="web")
        operation.refresh_from_db()

        item = serialize_operation(operation)

        self.assertEqual((item["requested_actor"], item["requested_interface"]), ("operator", "mcp"))
