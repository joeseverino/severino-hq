"""The bridge takes in no secret: a credential anywhere in a payload is struck at its door,
which strikes no name the contract declares."""

import json
from typing import Any

from django.test import TestCase

from hq.domains.control_plane.bridge_actions import DECLARED
from hq.domains.control_plane.bridge_contract import contract
from hq.domains.control_plane.models import RefusedReport
from hq.domains.control_plane.observations.contract import schema_nodes
from hq.domains.control_plane.secret_shapes import REDACTED, struck

from . import bridge_client
from .bridge_client import EXAMPLES

SCHEMAS = contract()["components"]["schemas"]

# A synthetic of each credential the controller holds or mints, assembled here
# so the source holds none whole.
SECRETS = {
    "a private key": "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIBexample",
    "an OpenSSH private key": "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaA",
    **{f"a GitHub {prefix} token": prefix + "Ex4mple" * 6 for prefix in ("ghp_", "gho_", "ghs_", "ghu_", "ghr_")},
    "a stateless GitHub token": "ghs_" + "123456_eyJhbGciOiJSUzI1NiJ9" + ".eyJpc3MiOiIxMjM0NTYifQ" + ".c2lnbmF0dXJl",
    "a fine-grained GitHub token": "github_" + "pat_11EXAMPLE0" + "a" * 60,
    "a Tailscale key": "tskey-" + "api-kEXAMPLE1CNTRL-" + "e" * 30,
    "a Cloudflare token": "cfut_" + "E" * 40 + "0a1b2c3d",
    "a 1Password service account token": "ops_" + "eyJ" + "e" * 60,
    "a Portainer access token": "ptr_" + "E" * 43 + "=",
    "an age identity": "AGE-SECRET-" + "KEY-1" + "Q" * 58,
    "a JSON Web Token": "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJleGFtcGxlIn0" + ".c2lnbmF0dXJlLWV4YW1wbGU",
}


def _strings(value: Any, path: tuple[str | int, ...] = ()):
    """Every string leaf of ``value``, by its path."""

    if isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, (*path, index))
    elif isinstance(value, str):
        yield path


def _planted(value: Any, path: tuple[str | int, ...], text: str) -> Any:
    copy = json.loads(json.dumps(value))
    node = copy
    for part in path[:-1]:
        node = node[part]
    node[path[-1]] = f"{node[path[-1]]} {text} rejected"
    return copy


def _pointer(path: tuple[str | int, ...]) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _at(value: Any, path: tuple[str | int, ...]) -> Any:
    for part in path:
        value = value[part]
    return value


class InboundDoorTests(TestCase):
    def test_a_secret_in_any_string_of_any_payload_is_struck_where_it_stands(self):
        # The actions where a planted string still conforms, so the action ran
        # on what the door struck.
        reached: set[str] = set()
        ran: list[tuple[str, Any]] = []
        app = bridge_client.recording(ran)
        for action, payload in EXAMPLES.items():
            for path in _strings(payload):
                for shape, secret in SECRETS.items():
                    planted = _planted(payload, path, secret)
                    ran.clear()
                    with (
                        self.subTest(action=action, at=_pointer(path), shape=shape),
                        self.assertLogs("severino.bridge", "WARNING") as logged,
                    ):
                        answer = bridge_client.send(action, planted, app)
                        self.assertNotIn(secret, answer.body.decode())
                        self.assertNotIn(secret, "\n".join(logged.output))
                        self.assertIn(_pointer(path), "\n".join(logged.output))
                        if DECLARED[action].refusal(planted) is not None:
                            # A member the controller fills from a closed list.
                            self.assertEqual(answer.status, 422, answer.body)
                            continue
                        reached.add(action)
                        self.assertEqual(answer.status, 200, answer.body)
                        [(name, given)] = ran
                        self.assertEqual(name, action)
                        self.assertNotIn(secret, json.dumps(given))
                        self.assertIn(REDACTED, _at(given, path))
        self.assertEqual(reached, set(EXAMPLES))

    def test_a_secret_in_a_query_is_refused_and_kept_nowhere(self):
        ran: list[tuple[str, Any]] = []
        token = SECRETS["a GitHub ghs_ token"]
        answer = bridge_client.request("/claim", query={"controller-id": token}, app=bridge_client.recording(ran))
        self.assertEqual((answer.status, ran), (422, []), answer.body)
        self.assertIn("/controller-id", answer.json()["detail"])
        # The refusal is a record of its own, naming no controller.
        (row,) = RefusedReport.objects.all()
        self.assertEqual(row.controller_id, "")
        self.assertNotIn(token, row.detail)


class DeclaredNameTests(TestCase):
    def test_every_name_the_contract_declares_passes_unchanged(self):
        # Under a member the contract leaves open, holding a string: the one
        # value a name alone would strike.
        keys = (value for name in ("ResourceKind", "SweptKind", "ReadingPartName") for value in SCHEMAS[name]["enum"])
        status = dict.fromkeys((*keys, *(member for _, member, _ in _members())), "example")
        self.assertTrue(struck(status)[1], "no declared name reads as a secret's")
        ran: list[tuple[str, Any]] = []
        answer = bridge_client.send("report", {**EXAMPLES["report"], "status": status}, bridge_client.recording(ran))
        self.assertEqual(answer.status, 200, answer.body)
        self.assertEqual(ran[0][1]["status"], status)

    def test_a_declared_name_that_reads_as_a_secrets_holds_no_text(self):
        # The door lets a credential's own name past, so its member takes only
        # words the contract lists. GitHub's permission names hold a level the
        # controller writes, and the door reads the listener's token itself.
        worded = {"GitHubInstallationRecord", "InboundArrival"}
        for schema, member, said in _members():
            if schema in worded or not struck({member: "example"})[1]:
                continue
            with self.subTest(schema=schema, member=member):
                open_text = [
                    node for node in schema_nodes(said) if "string" in node.get("type", ()) and "enum" not in node
                ]
                self.assertEqual(open_text, [])


def _members():
    """Every member the contract declares: its component's name, its own and its schema."""

    for name, schema in SCHEMAS.items():
        for node in schema_nodes(schema):
            if isinstance(members := node.get("properties"), dict):
                yield from ((name, member, said) for member, said in members.items())
