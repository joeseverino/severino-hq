"""Seeing what the providers hold: what a sweep records, what a reading stands for, and what an observation is."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.testing import declare

from ..findings.derived import estate_findings
from ..report_testing import bridged, refused_part
from ..security import cli_principal
from .inventory_records import A_REWRITE, ANOTHER
from .test_findings import observed


class RecordingTests(TestCase):
    def test_a_kind_this_hq_does_not_know_is_ignored_not_rejected(self):
        """A controller ahead of this HQ must not take the whole sweep down."""
        result = bridged(
            "inventory",
            {
                "invented.kind": {"ok": True, "records": [{}]},
                "adguard.rewrite": {"ok": True, "records": [A_REWRITE]},
            },
        )

        self.assertEqual(result["recorded"], ["adguard.rewrite"])

    def test_a_connection_refused_keeps_its_last_records_beside_what_the_others_gave(self):
        def sweep(*records, **report):
            bridged("inventory", {"adguard.rewrite": {"ok": True, "records": list(records), **report}})
            return ProviderInventory.objects.get(kind="adguard.rewrite").records

        mine, theirs = A_REWRITE | {"connection_ref": "example-a"}, ANOTHER | {"connection_ref": "example-b"}
        sweep(mine, theirs)
        seen_before = timezone.now() - timedelta(hours=6)
        for name, record in (("mine", mine), ("theirs", theirs)):
            spec = {"domain": record["domain"], "answer": record["answer"]}
            observed(declare(name, "adguard.rewrite", spec), seen_before if name == "theirs" else timezone.now())
        moved = mine | {"answer": "10.0.0.12"}

        partly = sweep(moved, refused_parts=[refused_part("", connection_ref="example-b", reason="Timed out")])
        self.assertEqual([record["answer"] for record in partly], ["10.0.0.12", theirs["answer"]])
        # What it declares is unread there, not missing.
        self.assertEqual(estate_findings(principal=cli_principal(), rule="skipped-by-a-sweep"), ())
        # The same connection answering without it says the record is gone.
        self.assertEqual([record["domain"] for record in sweep(moved)], [mine["domain"]])
        missing = estate_findings(principal=cli_principal(), rule="skipped-by-a-sweep")
        self.assertEqual([finding.claim for finding in missing], ["Missing from HQ's last read"])
