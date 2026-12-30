"""What a resource's page says of it, and what it hands over."""

import json
from datetime import UTC, datetime
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from pydantic import ValidationError

from hq.platform.application.capabilities import Ran
from hq.platform.application.command_center import command_center
from hq.platform.application.containers.running import EXAMPLES
from hq.platform.application.controller import ControllerReport, report_operation
from hq.platform.application.findings.rules import finding_rules
from hq.platform.application.inventory_testing import store
from hq.platform.application.markup_testing import hrefs, select, text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.resource_refusals import RECORDS
from hq.platform.application.resources import get_resource
from hq.platform.core.testing import READER, claimed, connection, declare, managing_everything, operator

from ..models import ManagedResource, OperationRequest
from ..provider_adapters.cloudflare import _dns_record_readout
from ..providers import validate_spec
from .certificate_cases import certificate_spec, declare_targets

ON_BOX = {"host": "example-box", "host_address": "192.0.2.10", "connection_ref": "example-portainer"}
MARK = "Mark as intended"


class CertificatePageTests(TestCase):
    def setUp(self):
        operator(self.client)
        self.resource = declare("example-wildcard", "tls.certificate", certificate_spec())

    def page(self, name="detail"):
        return self.client.get(reverse(f"control_plane:{name}", args=[self.resource.key]))

    def operation(self, **fields):
        return OperationRequest.objects.create(
            resource=self.resource,
            action=OperationRequest.Action.RECONCILE,
            requested_interface="web",
            idempotency_key=str(fields),
            input={"generation": self.resource.generation},
            **fields,
        )

    def test_only_the_public_certificate_is_handed_over_and_never_printed(self):
        for pem, status in (
            ("-----BEGIN PRIVATE KEY-----\nunsafe\n", 500),
            ("-----BEGIN CERTIFICATE-----\npublic\n", 200),
        ):
            with self.subTest(status=status):
                self.resource.status = certificate_served(certificate_pem=pem)
                self.resource.save(update_fields=("status",))

                download = self.page("certificate_download")

                self.assertEqual(download.status_code, status)
                self.assertEqual(download.content == pem.encode(), status == 200)
                self.assertNotIn(pem.split("\n")[0], text(self.page()))
        self.assertIn(download.request["PATH_INFO"], hrefs(self.page()))
        self.assertIn("attachment", download["Content-Disposition"])

    def test_a_server_whose_caddy_is_not_running_is_named_as_not_serving_yet(self):
        managing_everything()
        declare_targets()
        self.resource.status = certificate_served(not_running=["edge-caddy"])
        self.resource.save(update_fields=("status",))

        self.assertIn("edge-caddy", text(self.page()))
        # Nor as checked at its name, where something else may answer.
        read = get_resource(RECORDS, self.resource.key, principal=READER)
        self.assertEqual(set(read["checked"]), {"a-shared-host"})

    def test_history_names_each_consumer_that_serves_another_certificate_and_none_that_gave_no_answer(self):
        served = {"consumer": "caddy", "domain": "hq.example.test", "fingerprint_sha256": "observed"}
        for state, consumer, affected in (
            (OperationRequest.State.SUCCEEDED, served, []),
            (OperationRequest.State.FAILED, served | {"matches_expected": False}, [("caddy", "hq.example.test")]),
        ):
            with self.subTest(state=state):
                OperationRequest.objects.all().delete()
                result = {"message": "Checked.", "status": {"consumers": [consumer]}}
                self.operation(state=state, completed_at=timezone.now(), result=result)

                sections = self.page().context["sections"]

                (history,) = (each for each in sections if getattr(each, "id", "") == "history")
                (evidence,) = (row.evidence for table in history.bodies for row in table.rows)
                shown = evidence.affected if evidence else ()
                self.assertEqual([(item["consumer"], item["domain"]) for item in shown], affected)

    def test_a_failed_report_keeps_the_last_verified_status(self):
        verified = {"not_after": "2026-10-23T00:00:00+00:00", "certificate_pem": "public"}
        self.resource.status = verified
        self.resource.save(update_fields=("status",))
        operation = self.operation(**claimed())

        report_operation(
            str(operation.id),
            ControllerReport(
                success=False, observed_generation=self.resource.generation, status={"certificate_name": "new"}
            ),
            controller_id="example-controller",
        )

        self.resource.refresh_from_db()
        operation.refresh_from_db()
        self.assertEqual(self.resource.status, verified)
        self.assertEqual(operation.result["status"], {"certificate_name": "new"})


class PageTests(TestCase):
    def test_a_record_names_the_machine_its_provider_runs_on_and_the_one_it_leads_to(self):
        declare("example-host", "machine", {"name": "example-host", "addresses": ["192.0.2.9"]})
        declare("app-server", "machine", {"name": "app-server", "addresses": ["192.0.2.10"]})
        declare("a-controller", "machine", {"name": "a-controller", "addresses": ["192.0.2.11"]})
        rewrite = declare("an-app-dns", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})

        for endpoint, runs_on in (
            ("https://192.0.2.9:3000", "example-host"),
            # Loopback is the machine of the controller that reads through it.
            ("http://127.0.0.1:3000", "a-controller"),
        ):
            with self.subTest(endpoint):
                connection("adguard", "an-adguard", controller_id="a-controller", endpoint=endpoint)

                read = get_resource(RECORDS, rewrite.key, principal=READER)

                named = {edge: read[edge]["name"] for edge in ("provider_machine", "origin_machine")}
                self.assertEqual(named, {"provider_machine": runs_on, "origin_machine": "app-server"})

    def test_every_check_search_offers_opens_its_row_on_the_checks_page(self):
        managing_everything()
        operator(self.client)
        offered = command_center("", principal=READER)["checks"]
        page = self.client.get(reverse("control_plane:finding-rules"))

        self.assertEqual([item.name for item in offered], [rule.name for rule in finding_rules()])
        for item in offered:
            with self.subTest(item.name):
                path, _, anchor = item.url.partition("#")
                self.assertEqual(path, page.request["PATH_INFO"])
                self.assertEqual(len(select(page, "id", anchor)), 1)

    def test_an_edit_opened_to_mark_a_check_intended_keeps_those_already_marked(self):
        operator(self.client)
        held = {"own-network": "It answers DNS at the machine's address."}
        spec = {"host": "example-box", "name": "dns", "connection_ref": "example-portainer", "by_design": held}
        declare("example-box-dns", "portainer.container", spec)

        edit = reverse("control_plane:edit", args=["example-box-dns"])
        form = self.client.get(edit, {"by_design": json.dumps({"not-root": ""})}).context["form"]
        rows = form["by_design"].value()
        # The check stands chosen, and a person types why.
        self.assertEqual(rows, [["own-network", held["own-network"]], ["not-root", ""]])

        def saved(why: str):
            stood = {"enabled": "on", "expected_updated_at": form["expected_updated_at"].value()}
            return self.client.post(
                edit, form_keyed({**spec, **stood, "by_design": [*rows[0], "not-root", why, "", ""]})
            )

        self.assertContains(saved(" "), "Enter the reason in each row.", status_code=400)
        saved("It binds port 53.")
        marked = ManagedResource.objects.get(key="example-box-dns").spec["by_design"]
        self.assertEqual(marked, {**held, "not-root": "It binds port 53."})


class ContainerRecordPageTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare("example-box", "machine", {"name": "example-box", "addresses": ["192.0.2.10"]})
        for name in ("web", "gone"):
            spec = {"host": "example-box", "name": name, "connection_ref": "example-portainer"}
            declare(f"example-box-{name}", "portainer.container", spec)
        # The sweep reads the machine and finds only one of the two declared.
        store(
            "portainer.container",
            {**ON_BOX, "name": "web", "stack": "web", "image": "example/web:1.0.0", "state": "running", "ports": []},
        )

    def open(self, name: str = "web", **runtime):
        store("portainer.runtime", {**ON_BOX, **EXAMPLES.kept, "container": "web", **runtime})
        self.url = reverse("control_plane:detail", args=[f"example-box-{name}"])
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response

    def test_a_container_the_reading_lacks_still_has_its_page(self):
        gone, web = self.open("gone").context, self.open("web").context

        # Nothing runs, so the page keeps the record's own status.
        self.assertIsNone(gone["view"].container.standing)
        self.assertTrue(gone["page_status"])
        self.assertIsNotNone(web["view"].container.standing)

    def test_each_check_it_fails_is_marked_intended_from_its_own_row_and_each_press_stands_once(self):
        page = self.open(privileged=True, pid_mode="host")
        problems = page.context["view"].container.problems

        marks = [press["url"] for row in problems["runtime"] for press in row["presses"] if press["label"] == MARK]
        self.assertEqual(len(set(marks)), 2)
        self.assertTrue(all("by_design" in url for url in marks))
        # Above the page stands one row for them all, leading nowhere it already is.
        (above,) = problems["page"]
        led = [press["url"] for press in above["presses"]]
        self.assertNotIn(self.url, led)
        drawn = page.content.decode()
        for row in problems["runtime"]:
            for press in row["presses"]:
                with self.subTest(press["label"], url=press["url"]):
                    self.assertEqual(drawn.count(escape(press["url"])), 1 + (press["url"] in led))


class ToolsTests(TestCase):
    def test_a_lookup_is_asked_by_get_and_only_a_press_reads_a_stored_answer_again(self):
        operator(self.client)
        address = "203.0.113.7"
        observed = datetime(2026, 1, 2, tzinfo=UTC).isoformat()
        stored = Ran({"ok": True, "address": address, "version": 4, "observed_at": observed})
        with mock.patch("hq.domains.control_plane.tool_views.run_capability", return_value=stored) as run:
            page = self.client.get(reverse("control_plane:tools"), {"tab": "dns", "address": address, "refresh": "1"})
        self.assertTrue(run.called)
        self.assertFalse(any(call.args[1].get("refresh") for call in run.call_args_list), "a GET reached out again")
        (again,) = select(page, "formaction", reverse("address_look_up"))
        self.assertEqual((again.attrs["name"], again.attrs["value"]), ("address", address))

        with mock.patch("hq.platform.core.writes.run_posted", return_value=Ran({"ok": True})) as run:
            self.client.post(again.attrs["formaction"], form_keyed({"address": address}))
        self.assertEqual(run.call_args.args[2], {"address": address, "refresh": True})

    def test_a_refused_lookup_says_why_beside_its_own_field(self):
        operator(self.client)
        page = self.client.get(reverse("control_plane:tools"), {"name": "not a name"})
        (field,) = select(page, "name", "name")
        self.assertEqual(field.attrs["aria-invalid"], "true")
        self.assertContains(page, "Write it like example.com.", count=1)


class DeclaredShapeTests(SimpleTestCase):
    def test_a_dns_record_reads_as_drifted_exactly_when_the_world_departs(self):
        cname = {"record_type": "CNAME", "content": "example.pages.dev", "priority": None, "proxied": True, "ttl": 1}
        mx = {"record_type": "MX", "content": "mx.example.com", "priority": 10}
        for case, spec, status, drifts in (
            ("matching", cname, {**cname, "record_id": "abc"}, False),
            ("another content", mx, {**mx, "content": "old.example.com"}, True),
            ("another priority", mx, {**mx, "priority": 20}, True),
        ):
            with self.subTest(case):
                _, desired, observed, _ = _dns_record_readout(spec, status)[0]
                self.assertEqual(desired != observed, drifts)
        # One never read says nothing of the world.
        self.assertEqual(_dns_record_readout(mx, {})[0][2], "")

    def test_a_machine_whose_name_is_no_path_segment_is_refused_and_a_stored_one_still_opens(self):
        with self.assertRaises(ValidationError):
            validate_spec("machine", {"name": "a/b"})
        for name, page in (("a-box", "control_plane:machine"), ("a/b", "control_plane:detail")):
            with self.subTest(name=name):
                resource = ManagedResource(key="a-box", kind="machine", spec={"name": name})
                self.assertEqual(resource.get_absolute_url(), reverse(page, args=["a-box"]))
