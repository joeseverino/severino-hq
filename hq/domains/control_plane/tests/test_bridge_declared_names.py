"""The bridge's door strikes no name the contract declares, read from the contract itself."""

import json
from dataclasses import replace
from typing import Any

from django.test import TestCase
from pydantic_core import to_jsonable_python

from hq.domains.control_plane import bridge_application
from hq.domains.control_plane.bridge_actions import ACTIONS, DECLARED
from hq.domains.control_plane.bridge_contract import contract
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.permissions import GitHub
from hq.domains.control_plane.provider_adapters.github import CONNECTIONS
from hq.domains.control_plane.secret_shapes import REDACTED

from . import bridge_client


def _properties(node: Any):
    """Every property name a schema node declares, at any depth."""

    if isinstance(node, dict):
        if isinstance(node.get("properties"), dict):
            yield from node["properties"]
        for child in node.values():
            yield from _properties(child)
    elif isinstance(node, list):
        for child in node:
            yield from _properties(child)


def _kinds() -> set[str]:
    schemas = contract()["components"]["schemas"]
    return {kind for name in ("ResourceKind", "SweptKind") for kind in schemas[name]["enum"]}


def _recording(ran: list[tuple[str, Any]]):
    def noted(name: str):
        return lambda parameters, payload: ran.append((name, to_jsonable_python(payload))) or {"ok": True}

    return bridge_application.bridge(tuple(replace(action, run=noted(action.name)) for action in ACTIONS))


def _send(action: str, payload: Any, ran: list[tuple[str, Any]]):
    names = set(DECLARED[action].query.parameters())
    query = {name: value for name, value in (("controller-id", "example"), ("operation", "1")) if name in names}
    return bridge_client.request(f"/{action}", query=query, body=json.dumps(payload).encode(), app=_recording(ran))


class DeclaredNameTests(TestCase):
    def test_every_kind_an_inventory_is_keyed_by_passes_unchanged(self):
        kinds = _kinds()
        self.assertTrue(kinds)
        inventory = {kind: {"ok": True, "records": []} for kind in sorted(kinds)}
        self.assertIsNone(DECLARED["inventory"].refusal(inventory))
        ran: list[tuple[str, Any]] = []
        answer = _send("inventory", inventory, ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran, [("inventory", inventory)])

    def test_every_property_the_contract_declares_passes_unchanged(self):
        # Each name under a member the contract leaves open, holding a string,
        # the one value a name alone would strike.
        names = set(_properties(contract()["components"]["schemas"]))
        self.assertTrue(names)
        status = dict.fromkeys(sorted(names), "example")
        report = {"success": True, "observed_generation": 1, "status": status, "conditions": [], "message": ""}
        self.assertIsNone(DECLARED["report"].refusal(report))
        ran: list[tuple[str, Any]] = []
        answer = _send("report", report, ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran[0][1]["status"], status)

    def test_every_reading_part_a_record_is_keyed_by_passes_unchanged(self):
        # A record's alert counts are keyed by part, and a part's name may
        # sound like a secret (leaked credentials).
        parts = [part for part in contract()["components"]["schemas"]["ReadingPartName"]["enum"] if part]
        self.assertTrue(parts)
        record = {"name": "example", "by_part": dict.fromkeys(parts, "example")}
        inventory = {min(_kinds()): {"ok": True, "records": [record]}}
        ran: list[tuple[str, Any]] = []
        answer = _send("inventory", inventory, ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran, [("inventory", inventory)])


# A repository's access as the controller writes it: the workflow token's
# permission and GitHub's secret scanning statuses carry names the door strikes
# when the contract does not declare them.
ACCESS = {
    "visibility": "private",
    "collaborators": [{"login": "example", "role": "admin"}],
    "deploy_keys": [],
    "allowed_actions": "selected",
    "pinning_required": True,
    "token": "read",
    "token_approves_reviews": False,
    "vulnerability_alerts": True,
    "security": {"secret_scanning": "enabled", "secret_scanning_push_protection": "enabled"},
}


class RepositoryAccessTests(TestCase):
    def test_a_repositorys_access_passes_the_door_and_its_schema_unchanged(self):
        record = {"connection_ref": "example", "repository": "example/alpha", "access": ACCESS}
        inventory = {"github.repository": {"ok": True, "records": [record]}}
        ran: list[tuple[str, Any]] = []
        answer = _send("inventory", inventory, ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran, [("inventory", inventory)])
        kept, refused = OBSERVATIONS["github.repository"].record.clean([record])
        self.assertEqual((kept[0]["access"], refused), (ACCESS, 0))


def _installed(permissions: dict[str, str]) -> dict[str, Any]:
    record = {"connection_ref": "example", "installation": 1, "account": "example", "permissions": permissions}
    return {"github.installation": {"ok": True, "records": [record]}}


class InstallationPermissionTests(TestCase):
    def test_a_permission_github_names_with_a_secrets_word_passes_and_counts_as_granted(self):
        # GitHub's app-permissions names for secret scanning alerts and Actions secrets.
        inventory = _installed({"secret_scanning_alerts": "read", "secrets": "read"})
        ran: list[tuple[str, Any]] = []
        answer = _send("inventory", inventory, ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran, [("inventory", inventory)])
        passed = ran[0][1]["github.installation"]["records"][0]
        self.assertEqual(CONNECTIONS["github_app"].grants.short(passed, (GitHub.SECRET_SCANNING_ALERTS_READ,)), ())

    def test_a_permission_github_does_not_name_is_struck_by_its_secrets_word(self):
        ran: list[tuple[str, Any]] = []
        answer = _send("inventory", _installed({"example_secret": "example-value"}), ran)
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran[0][1]["github.installation"]["records"][0]["permissions"], {"example_secret": REDACTED})

    def test_a_declared_name_holding_anything_but_its_words_is_refused(self):
        # The names the door takes as the contract's own hold only a status,
        # so a credential sent under one never reaches a stored record.
        for access in (
            {**ACCESS, "token": "not-a-permission-example"},
            {**ACCESS, "security": {"secret_scanning": "not-a-status-example"}},
        ):
            with self.subTest(access=access):
                record = {"connection_ref": "example", "repository": "example/alpha", "access": access}
                self.assertEqual(OBSERVATIONS["github.repository"].record.clean([record]), ([], 1))
