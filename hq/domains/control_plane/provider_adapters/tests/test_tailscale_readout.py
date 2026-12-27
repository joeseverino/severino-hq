"""The tailnet policy's summary counts what its document holds."""

import json

from django.test import SimpleTestCase

from ..tailscale import _policy_readout


class PolicyReadoutTests(SimpleTestCase):
    def test_the_document_read_or_else_declared_is_counted_and_an_unreadable_one_says_nothing(self):
        # The status stores the document as text: it has no "grants" key.
        document = json.dumps(
            {
                "groups": {"group:admins": ["someone@example.com"], "group:ops": []},
                "grants": [{"src": ["group:admins"], "dst": ["tag:server"], "ip": ["*"]}],
                "tests": [{"src": "someone@example.com", "accept": ["tag:server:22"]}],
            }
        )
        acls = json.dumps({"acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}] * 3})
        for case, spec, status, grants, groups, tests in (
            ("read", {}, {"document": document}, "1", "2", "1"),
            ("declared, before a read", {"document": document}, None, "1", "2", "1"),
            ("acls, counted as grants", {"document": acls}, {}, "3", "0", "0"),
            ("unreadable", {"document": "{not json"}, {}, "", "", ""),
        ):
            with self.subTest(case):
                counts = {label: value for label, _hint, value, _ in _policy_readout(spec, status)}
                self.assertEqual(counts, {"Grants": grants, "Groups": groups, "Tests": tests})
