import json

from django.test import SimpleTestCase

from hq.platform.application.tailnet import policy_allowing


def allowing(policy: dict, port: int = 443) -> dict:
    """The amended policy, parsed."""

    return json.loads(policy_allowing(json.dumps(policy), source="tag:watcher", target="tag:web", port=port))


class GrantTests(SimpleTestCase):
    def test_a_path_no_grant_names_gets_a_grant_of_its_own(self):
        policy = allowing({"grants": [{"src": ["tag:other"], "dst": ["tag:web"], "ip": ["tcp:443"]}]})

        self.assertEqual(policy["grants"][-1], {"src": ["tag:watcher"], "dst": ["tag:web"], "ip": ["tcp:443"]})
        self.assertEqual(len(policy["grants"]), 2)

    def test_a_grant_between_the_two_has_the_port_appended(self):
        policy = allowing({"grants": [{"src": ["tag:watcher"], "dst": ["tag:web"], "ip": ["tcp:22"]}]})

        self.assertEqual(policy["grants"], [{"src": ["tag:watcher"], "dst": ["tag:web"], "ip": ["tcp:22", "tcp:443"]}])

    def test_a_path_already_granted_proposes_nothing(self):
        granted = {"grants": [{"src": ["tag:watcher"], "dst": ["tag:web"], "ip": ["tcp:443"]}]}

        self.assertEqual(allowing(granted), granted)


class PolicyTestTests(SimpleTestCase):
    def test_a_test_denying_the_path_now_accepts_it(self):
        policy = allowing(
            {"tests": [{"src": "tag:watcher", "deny": ["tag:web:443", "tag:db:5432"], "accept": ["tag:web:80"]}]}
        )

        self.assertEqual(
            policy["tests"],
            [{"src": "tag:watcher", "deny": ["tag:db:5432"], "accept": ["tag:web:80", "tag:web:443"]}],
        )

    def test_a_test_left_denying_nothing_loses_its_deny_list(self):
        policy = allowing({"tests": [{"src": "tag:watcher", "deny": ["tag:web:443"], "accept": ["tag:web:443"]}]})

        self.assertEqual(policy["tests"], [{"src": "tag:watcher", "accept": ["tag:web:443"]}])

    def test_another_source_or_protocol_and_an_unrelated_denial_stay(self):
        tests = [
            {"src": "tag:other", "deny": ["tag:web:443"]},
            {"src": "tag:watcher", "proto": "udp", "deny": ["tag:web:443"]},
            {"src": "tag:watcher", "deny": ["tag:web:22"]},
        ]

        policy = allowing({"tests": tests})

        self.assertEqual(policy["tests"], tests)
