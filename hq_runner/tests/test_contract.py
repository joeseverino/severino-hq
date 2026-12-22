"""What the worker reports conforms to the bridge contract, and each word of it
and each key of the connections document the worker names itself is one the
contracts HQ emits declare. Its bounds are read from the contract
(``hq_runner/contract.py``).
"""

import json
import tempfile
import unittest
from pathlib import Path

from django.test import tag

from hq_runner import contract, events, worker

ROOT = Path(__file__).resolve().parents[2]
CONNECTIONS = ROOT / "controller" / "api" / "hq-connections.openapi.json"


@tag("source")
class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.document = json.loads(contract.PATH.read_text(encoding="utf-8"))
        cls.schemas = cls.document["components"]["schemas"]

    def refused(self, schema, said):
        """What the contract's ``schema`` refuses of ``said``."""
        from jsonschema import Draft202012Validator
        from referencing import Registry, Resource
        from referencing.jsonschema import DRAFT202012

        uri = "urn:hq-bridge"
        registry = Registry().with_resource(
            uri, Resource.from_contents(self.document, default_specification=DRAFT202012)
        )
        validator = Draft202012Validator({"$ref": f"{uri}#/components/schemas/{schema}"}, registry=registry)
        return [error.message for error in validator.iter_errors(said)]

    def test_a_bound_the_worker_reads_once_is_the_contract_s_wherever_it_applies(self):
        from hq_runner import catalog

        event, outcome = (self.schemas[name]["properties"] for name in ("RunEvent", "RunOutcome"))
        for part in ("task", "host", "message"):
            self.assertEqual(event[part]["maxLength"], outcome[part]["maxLength"])
        self.assertEqual(events.MESSAGE_LIMIT, event["warnings"]["items"]["maxLength"])
        self.assertEqual(events.MESSAGE_LIMIT, event["data"]["maxLength"])
        procedure = self.schemas["ScannedProcedure"]["properties"]
        self.assertEqual(procedure["preconditions"], procedure["verification"])
        self.assertLessEqual(catalog.MOST_FILES, self.schemas["SourceCatalog"]["properties"]["unpinned"]["maxItems"])

    def test_each_outcome_and_ending_the_worker_reports_is_one_the_contract_lists(self):
        outcomes = {"ok", "changed", *events._OUTCOMES.values()}
        self.assertLessEqual(outcomes, set(self.schemas["RunEvent"]["properties"]["outcome"]["enum"]))
        endings = {value for name, value in vars(worker).items() if name.isupper() and isinstance(value, str)}
        self.assertLessEqual(set(self.schemas["RunOutcome"]["properties"]["ending"]["enum"]), endings)

    def test_what_the_worker_reports_of_the_recorded_run_conforms_to_run_stated(self):
        from . import fakes

        said = events.stated(fakes.READINGS, ("app.example.com", "db.example.com")).as_report()

        self.assertEqual(set(said["readings"]), {"app.example.com", "db.example.com"})
        self.assertEqual(self.refused("RunStated", said), [])

    def test_each_renewal_the_worker_sends_of_the_recorded_run_conforms_to_run_progress(self):
        from hq_runner.journal import Journal

        from . import fakes

        bridge = fakes.Bridge(fakes.pending())
        with tempfile.TemporaryDirectory() as scratch:
            worker.work_once(
                bridge,
                controller_id=fakes.WORKER,
                profile=fakes.PRIVILEGE,
                installed=fakes.installed,
                reach=fakes.reach,
                journal=Journal(Path(scratch) / "journal.json"),
                runner=fakes.Runner(fakes.RECORDED, status="failed"),
                scan=fakes.scanned,
                clock=fakes.Clock(),
            )

        self.assertTrue(any("events" in sent for sent in bridge.progress))
        for sent in bridge.progress:
            self.assertEqual(self.refused("RunProgress", sent), [])

    def test_each_kind_of_unpinned_path_is_the_contract_s(self):
        from hq_runner import catalog

        kinds = {found["kind"] for found in catalog.unpinned(["ansible.cfg", "library/x.py", "group_vars/all.yml"])}
        self.assertEqual(kinds, set(self.schemas["UnpinnedPath"]["properties"]["kind"]["enum"]))

    def test_the_recorded_scan_conforms_to_source_catalog(self):
        recorded = json.loads((Path(__file__).with_name("recorded_scan.json")).read_text(encoding="utf-8"))

        self.assertEqual(self.refused("SourceCatalog", recorded), [])

    def test_a_call_is_held_to_the_bridge_s_bounds(self):
        lease = self.schemas["LeaseSeconds"]
        self.assertLessEqual(lease["minimum"], worker.LEASE_SECONDS)
        self.assertLessEqual(worker.LEASE_SECONDS, lease["maximum"])
        self.assertIn("Degraded", self.schemas["ConditionType"]["enum"])
        self.assertLessEqual({"Held", "Cancelled"}, set(self.schemas["Renewal"]["properties"]["reason"]["enum"]))


@tag("source")
class ConnectionsDocumentTests(unittest.TestCase):
    def test_each_key_the_worker_reads_is_one_the_document_declares(self):
        from hq_runner import connections

        schemas = json.loads(CONNECTIONS.read_text(encoding="utf-8"))["components"]["schemas"]
        self.assertLessEqual(set(connections.DOCUMENT_KEYS), set(schemas["Document"]["properties"]))
        self.assertLessEqual(set(connections.CONNECTION_KEYS), set(schemas["Connection"]["properties"]))
        self.assertLessEqual(set(connections.TRANSPORT_KEYS), set(schemas["SSHTransport"]["properties"]))
