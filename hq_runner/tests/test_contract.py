"""Each word the worker names itself, of what it sends and of the connections
document it reads, is one the contracts HQ emits declare. Its bounds are read
from the contract (``hq_runner/contract.py``), and what a pass sends is held to
it there (``test_worker``).
"""

import json
import unittest
from functools import cache
from pathlib import Path
from typing import Any

from django.test import tag
from jsonschema import Draft202012Validator

from hq_runner import catalog, connections, contract, events, worker

ROOT = Path(__file__).resolve().parents[2]
CONNECTIONS = ROOT / "controller" / "api" / "hq-connections.openapi.json"


@cache
def _held_to(schema: str) -> Draft202012Validator:
    document = json.loads(contract.PATH.read_text(encoding="utf-8"))
    return Draft202012Validator({**document, "$ref": f"#/components/schemas/{schema}"})


def departures(schema: str, said: Any) -> list[str]:
    """Where ``said`` departs from the contract's ``schema``."""

    return [f"{error.json_path}: {error.message}" for error in _held_to(schema).iter_errors(said)]


@tag("source")
class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schemas = json.loads(contract.PATH.read_text(encoding="utf-8"))["components"]["schemas"]

    def test_a_bound_the_worker_reads_once_is_the_contracts_wherever_it_applies(self):
        event, outcome = (self.schemas[name]["properties"] for name in ("RunEvent", "RunOutcome"))
        for part in ("task", "host", "message"):
            self.assertEqual(event[part]["maxLength"], outcome[part]["maxLength"])
        self.assertEqual(events.MESSAGE_LIMIT, event["warnings"]["items"]["maxLength"])
        self.assertEqual(events.MESSAGE_LIMIT, event["data"]["maxLength"])
        procedure = self.schemas["ScannedProcedure"]["properties"]
        self.assertEqual(procedure["preconditions"], procedure["verification"])
        self.assertLessEqual(catalog.MOST_FILES, self.schemas["SourceCatalog"]["properties"]["unpinned"]["maxItems"])
        lease = self.schemas["LeaseSeconds"]
        self.assertIn(worker.LEASE_SECONDS, range(lease["minimum"], lease["maximum"] + 1))
        self.assertLess(worker.RENEW_EVERY_SECONDS * 2, worker.LEASE_SECONDS, "a renewal may be missed once")

    def test_each_word_of_a_closed_list_is_the_contracts(self):
        def listed(schema: str, member: str) -> set[str]:
            return set(self.schemas[schema]["properties"][member]["enum"])

        self.assertLessEqual({"ok", "changed", *events._OUTCOMES.values()}, listed("RunEvent", "outcome"))
        endings = {value for name, value in vars(worker).items() if name.isupper() and isinstance(value, str)}
        self.assertLessEqual(listed("RunOutcome", "ending"), endings)
        self.assertLessEqual({"Held", "Cancelled"}, listed("Renewal", "reason"))
        kinds = {found["kind"] for found in catalog.unpinned(["ansible.cfg", "library/x.py", "group_vars/all.yml"])}
        self.assertEqual(kinds, listed("UnpinnedPath", "kind"))

    def test_the_recorded_scan_conforms_to_source_catalog(self):
        recorded = json.loads(Path(__file__).with_name("recorded_scan.json").read_text(encoding="utf-8"))
        self.assertEqual(departures("SourceCatalog", recorded), [])

    def test_each_key_the_worker_reads_is_one_the_connections_document_declares(self):
        schemas = json.loads(CONNECTIONS.read_text(encoding="utf-8"))["components"]["schemas"]
        for schema, read in (
            ("Document", connections.DOCUMENT_KEYS),
            ("Connection", connections.CONNECTION_KEYS),
            ("SSHTransport", connections.TRANSPORT_KEYS),
        ):
            self.assertLessEqual(set(read), set(schemas[schema]["properties"]))
