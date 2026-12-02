"""dev:look fails only on a gate's finding, and lists each report's beside its verdict, in whatever state of
its page the look found it."""

from django.test import SimpleTestCase

from tools.look import report

REPORTS = {
    ("example/one", 402): [
        "with every fold open: tables fit: table.data-table +40px",
        "at every width: rows unruled: table.data-table rows 2 and 3 at 320px",
    ],
    ("example/two", 402): [],
}


class LookReportTests(SimpleTestCase):
    def test_a_report_fails_nothing_and_is_listed(self):
        _, said, failed = report.closing("survey", REPORTS, None, "")
        self.assertFalse(failed)
        self.assertEqual([line for _, _, line in report.reported("survey", REPORTS)], REPORTS["example/one", 402])
        self.assertIn("2 reports", said[-1])

    def test_a_gate_fails_where_reports_stand_beside_it(self):
        found = {**REPORTS, ("example/two", 402): ["with every fold open: cells: div.example runs 9px past its cell"]}
        _, said, failed = report.closing("survey", found, None, "")
        self.assertTrue(failed)
        self.assertIn("example/two", said[-1])
        self.assertNotIn("example/one:", said[-1])

    def test_a_report_new_against_a_base_fails_nothing(self):
        _, _, failed = report.closing("survey", REPORTS, {("example/one", 402): []}, "base")
        self.assertFalse(failed)
