"""A controller report the bridge refuses is a finding until the same report is accepted."""

import json

from django.test import TestCase

from hq.domains.control_plane.models import RefusedReport
from hq.platform.application.findings.derived import findings
from hq.platform.application.security import Capability, Principal

from . import bridge_client

EVERYTHING = Principal("test", "operator", frozenset(Capability))


class RefusedReportTests(TestCase):
    def send(self, records: object, status: int, controller: str = "example-controller") -> list[dict]:
        """The open refusals once ``controller`` has sent an inventory of ``records``."""

        body = json.dumps({"adguard.rewrite": {"ok": True, "records": records}}).encode()
        answer = bridge_client.request("/inventory", query={"controller-id": controller}, body=body)
        self.assertEqual(answer.status, status, answer.body)
        return findings(principal=EVERYTHING, rule="report-refused")["findings"]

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
