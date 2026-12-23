"""What a resource's page says of it, and what it hands over."""

import json
from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from pydantic import ValidationError

from hq.platform.application.command_center import command_center
from hq.platform.application.controller import ControllerReport, report_operation
from hq.platform.application.findings.rules import finding_rules
from hq.platform.application.markup_testing import hrefs, select, text
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.resource_refusals import INFRASTRUCTURE
from hq.platform.application.resources import get_resource
from hq.platform.core.testing import READER, connection, declare, managing_everything, operator

from ..models import ManagedResource, OperationRequest
from ..provider_adapters.cloudflare import _dns_record_readout
from ..providers import validate_spec
from .certificate_cases import certificate_spec


class CertificatePageTests(TestCase):
    def setUp(self):
        operator(self.client)
        self.resource = declare("example-wildcard", "tls.certificate", certificate_spec())

    def page(self, name="detail"):
        return self.client.get(reverse(f"control_plane:{name}", args=[self.resource.key]))

    def operation(self, **fields):
        now = timezone.now()
        return OperationRequest.objects.create(
            resource=self.resource,
            action=OperationRequest.Action.RECONCILE,
            requested_interface="web",
            idempotency_key=str(fields),
            input={"generation": self.resource.generation},
            claimed_by="example-controller",
            claimed_at=now,
            lease_expires_at=now + timedelta(minutes=5),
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

    def test_history_names_each_consumer_that_serves_another_certificate_and_none_that_gave_no_answer(self):
        served = {"consumer": "npm", "domain": "hq.example.test", "fingerprint_sha256": "observed"}
        for state, consumer, affected in (
            (OperationRequest.State.SUCCEEDED, served, []),
            (OperationRequest.State.FAILED, served | {"matches_expected": False}, [("npm", "hq.example.test")]),
        ):
            with self.subTest(state=state):
                OperationRequest.objects.all().delete()
                result = {"message": "Checked.", "status": {"consumers": [consumer]}}
                self.operation(state=state, completed_at=timezone.now(), result=result)

                sections = self.page().context["sections"]

                (history,) = (each for each in sections if getattr(each, "id", "") == "history")
                (evidence,) = (row.evidence for table in history.bodies for row in table.rows)
                self.assertEqual([(item["consumer"], item["domain"]) for item in evidence.affected], affected)

    def test_a_failed_report_keeps_the_last_verified_status(self):
        verified = {"not_after": "2026-10-23T00:00:00+00:00", "certificate_pem": "public"}
        self.resource.status = verified
        self.resource.save(update_fields=("status",))
        operation = self.operation(state=OperationRequest.State.CLAIMED)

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
    def test_a_proxy_names_the_machine_it_runs_on_and_the_one_it_forwards_to(self):
        declare("example-host", "machine", {"name": "example-host", "addresses": ["192.0.2.9"]})
        declare("app-server", "machine", {"name": "app-server", "addresses": ["192.0.2.10"]})
        connection("npm", "an-npm", controller_id="example-host", endpoint="https://npm.example.test")
        proxy = declare(
            "an-app-proxy",
            "npm.proxy_host",
            {
                "domain_names": ["app.example.test"],
                "forward_scheme": "http",
                "forward_host": "192.0.2.10",
                "forward_port": 8000,
            },
        )

        read = get_resource(INFRASTRUCTURE, proxy.key, principal=READER)

        named = {edge: read[edge]["name"] for edge in ("provider_machine", "origin_machine")}
        self.assertEqual(named, {"provider_machine": "example-host", "origin_machine": "app-server"})

    def test_every_check_search_offers_opens_its_row_on_the_checks_page(self):
        managing_everything()
        operator(self.client)
        offered = command_center("", principal=READER, shown=True)["checks"]
        page = self.client.get(reverse("control_plane:checks"))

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

        response = self.client.get(
            reverse("control_plane:edit", args=["example-box-dns"]), {"by_design": json.dumps({"not-root": ""})}
        )

        self.assertEqual(response.context["form"].initial["by_design"], {**held, "not-root": ""})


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
