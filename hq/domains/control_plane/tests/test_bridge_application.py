"""The bridge application: what it refuses, where it can be reached from, and whose report it writes."""

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from django.test import TestCase
from django.urls import Resolver404, resolve
from pydantic import BaseModel, TypeAdapter

from hq.domains.analytics.services import record_analytics
from hq.domains.control_plane import bridge_application
from hq.domains.control_plane.bridge_actions import ACTIONS, DECLARED, Admission, Admitted, Problem
from hq.domains.control_plane.models import ManagedResource, ProviderConnection, RefusedReport
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.connections.rows import record_connections, record_step_failures
from hq.platform.application.findings.read import findings
from hq.platform.application.glance_refresh import record_dashboard_observations
from hq.platform.application.sealing import sealer
from hq.platform.application.security import internal_principal
from hq.platform.application.sweep import record_sweep
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import OPERATOR, managing_everything

from . import bridge_client
from .bridge_client import EXAMPLES

X = {"controller-id": "x"}


class RefusalTests(TestCase):
    """A call the contract does not describe is refused as a problem that says why."""

    def refused(self, status: int, detail: str, path: str, **request) -> str:
        answer = bridge_client.request(path, **request)
        self.assertEqual((answer.status, answer.media_type), (status, "application/problem+json"), answer.body)
        problem = answer.json()
        TypeAdapter(Problem).validate_python(problem, strict=True)
        self.assertEqual(problem["status"], status)
        self.assertIn(detail, problem["detail"])
        return problem["detail"]

    def test_a_request_the_contract_does_not_describe(self):
        for status, detail, path, request in (
            (404, "no such action", "/destroy", {}),
            (404, "no such action", "/claim/extra", {}),
            (404, "no such action", "/", {}),
            (405, "Method Not Allowed", "/registry", {"method": "GET"}),
            (400, "controller-id is required", "/claim", {}),
            (400, "force is not a known field", "/registry", {"query": {"force": "1"}}),
            (400, "controller-id must be one text", "/schedule", {"query": {"controller-id": ["a", "b"]}}),
            (400, "lease-seconds must be", "/claim", {"query": {**X, "lease-seconds": "29"}}),
            (400, "lease-seconds must be", "/claim", {"query": {**X, "lease-seconds": "3601"}}),
            (400, "lease-seconds must be", "/claim", {"query": {**X, "lease-seconds": "soon"}}),
            (400, "kind:action", "/claim", {"query": {**X, "capability": "no-colon"}}),
            (400, "registry takes no payload", "/registry", {"body": b"{}"}),
            (400, "not JSON", "/steps", {"query": X}),
            (400, "not JSON", "/steps", {"query": X, "body": b'{"open": '}),
            (400, "Managed resource was not found", "/export", {"query": {"resource": "absent"}}),
        ):
            with self.subTest(path=path, **request):
                self.refused(status, detail, path, **request)

    def test_a_payload_or_an_answer_over_the_limit(self):
        ran: list[tuple[str, Any]] = []
        steps = {"query": X, "app": bridge_client.recording(ran)}
        with patch.object(bridge_application, "MAX_BODY_BYTES", 8):
            # Declared too large, and too large without declaring it.
            self.refused(413, "larger", "/steps", body=b"[]", headers=((b"content-length", b"9"),), **steps)
            self.refused(413, "larger", "/steps", body=b"[" + b" " * 8 + b"]", **steps)
            self.refused(500, "larger than the bridge sends", "/registry")
        self.assertEqual(ran, [])

    def test_what_an_action_raises_reaches_the_caller_only_in_words_hq_wrote(self):
        class Step(BaseModel):
            attempts: int

        def said():
            raise ValueError("No step is named that.")

        def failed():
            raise RuntimeError("no such table: example_inside")

        for raises, status, detail in (
            (said, 400, "No step is named that."),
            (lambda: Step.model_validate({"attempts": "example_inside"}), 400, "attempts"),
            (failed, 500, "registry"),
        ):
            app = bridge_application.bridge(
                tuple(
                    replace(action, run=lambda parameters, payload, raises=raises: raises())
                    for action in ACTIONS
                    if action.name == "registry"
                )
            )
            with self.subTest(status=status, detail=detail), patch.object(bridge_application, "logger") as logged:
                self.assertNotIn("example_inside", self.refused(status, detail, "/registry", app=app))
                self.assertEqual(logged.exception.called, status == 500)


class ReachabilityTests(TestCase):
    """The bridge answers on its Unix socket and nowhere else; the web answers no bridge action."""

    def test_a_request_from_a_network_listener_is_refused_before_any_action(self):
        ran: list[tuple[str, Any]] = []
        app = bridge_client.recording(ran)
        for server in (("127.0.0.1", 8000), ("0.0.0.0", 8000), ("::1", 8000), None):
            for action in DECLARED:
                with self.subTest(server=server, action=action):
                    answer = bridge_client.request(f"/{action}", query=X, server=server, app=app)
                    self.assertEqual(answer.status, 403)
        self.assertEqual(ran, [])

    def test_no_web_route_is_a_bridge_action(self):
        from hq.config.asgi import application as web

        for action in DECLARED:
            with self.subTest(action=action), self.assertRaises(Resolver404):
                resolve(f"/{action}")
        mounted = [getattr(route, "app", None) for route in web.routes]
        for served in (bridge_application.application, bridge_client.worker(), bridge_client.events()):
            self.assertNotIn(served, mounted)
            self.assertNotIn(served.application, mounted)


class AdmittedTests(TestCase):
    """A controller's report is written only with the bridge's admission, and as that controller's."""

    # Every writer the bridge hands a controller's report, with a report it takes.
    WRITERS = (
        (record_sweep, EXAMPLES["inventory"]),
        (record_connections, []),
        (record_step_failures, []),
        (record_analytics, {"sites": []}),
        (record_dashboard_observations, []),
    )

    def test_nothing_but_the_bridges_own_admission_writes(self):
        principal = internal_principal("x")
        seal, _unseal = sealer(Admitted, Admission)
        with self.assertRaises(TypeError):
            Admitted("example-controller")  # type: ignore[call-arg]
        for name, admitted in (
            ("a stand-in", SimpleNamespace(controller_id="example-controller", principal=principal)),
            ("one never sealed", object.__new__(Admitted)),
            ("one sealed elsewhere", seal(Admission("example-controller", principal))),
        ):
            for writer, report in self.WRITERS:
                with self.subTest(admitted=name, writer=writer.__name__), self.assertRaises(TypeError):
                    writer(report, admitted=admitted)
        self.assertFalse(ProviderInventory.objects.exists() or ProviderConnection.objects.exists())

    def test_a_report_is_stored_against_its_controller_and_adopted_by_hq_itself(self):
        managing_everything()
        bridge_client.call("inventory", EXAMPLES["inventory"], controller_id="example-controller")

        self.assertEqual(ProviderInventory.objects.get(kind="adguard.rewrite").controller_id, "example-controller")
        adopted = ManagedResource.objects.get(kind="adguard.rewrite")
        (written,) = AuditLog.objects.filter(object_id=str(adopted.pk))
        self.assertEqual(written.action, AuditLog.Action.CREATED)
        self.assertEqual((written.metadata["interface"], written.metadata["actor"]), ("internal", "controller"))


class RefusedReportTests(TestCase):
    def send(self, records: object, status: int, controller: str = "example-controller") -> list[dict]:
        """The open refusals once ``controller`` has sent an inventory of ``records``."""

        body = json.dumps({"adguard.rewrite": {"ok": True, "records": records}}).encode()
        answer = bridge_client.request("/inventory", query={"controller-id": controller}, body=body)
        self.assertEqual(answer.status, status, answer.body)
        return findings(principal=OPERATOR, rule="report-refused")["findings"]

    def test_a_refused_report_is_one_finding_until_its_controllers_next_is_accepted(self):
        for _ in range(3):
            (finding,) = self.send(["app.example.com"], 422)

        said = " ".join([finding["title"], *(item["value"] for item in finding["evidence"])])
        self.assertIn("inventory", said)
        self.assertIn("adguard.rewrite.records[0]", said)
        # It says where the report departs, and never what was sent there.
        (row,) = RefusedReport.objects.all()
        self.assertNotIn("app.example.com", said + row.detail)

        self.assertEqual(len(self.send([], 200, controller="other-controller")), 1)
        self.assertEqual(self.send([], 200), [])
