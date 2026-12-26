"""Reachability answers, and the three of them there are.

HQ does not evaluate the policy: Tailscale does, during the sweep, and what
is stored is which principals a rule admits. So these fix the reading of that
answer: who counts as asking, what counts as an answer, and what counts as not
knowing. The last is the one worth having tests for, because a gap in the sweep
reported as "not allowed" is a lie that looks exactly like the truth.

Every pair on the operator's own tailnet is currently allowed (one owner, one
admin group) so a refusal cannot be observed there and is built here.
"""

import json

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.domains.control_plane.observations.tailscale import TailnetDeviceRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory

from ..facts import readings
from ..machines import machine
from ..tailnet import (
    Device,
    alias_owners,
    as_devices,
    by_device,
    device_at,
    may_reach,
    policy_allowing,
    proposed_grant,
)


def a_tailnet(*devices):
    ProviderInventory.objects.update_or_create(
        kind="tailscale.device",
        defaults={"records": list(devices), "observed_at": timezone.now()},
    )


def a_device(name, *, user="", tags=(), reach=()):
    return {
        "name": name,
        "user": user,
        "tags": list(tags),
        "reach": [
            {"port": port, "who": list(who), "rules": [{"who": list(who), "to": [], "line": 1}]} for port, who in reach
        ],
    }


class MayReachTests(TestCase):
    """Who a rule admits, who it leaves out, and what HQ was never told, which is no refusal."""

    def setUp(self):
        a_tailnet(
            a_device("a-laptop", user="someone@example.test", tags=["tag:office"]),
            a_device("a-nameless"),
            a_device("a-server", tags=["tag:server"], reach=[(443, ["someone@example.test"]), (22, ["tag:admin"])]),
        )

    def test_each_answer_says_what_it_rests_on(self):
        for asker, port, known, allowed, said, rules in (
            ("a-laptop", 443, True, True, "someone@example.test", 1),
            # Refused, it says who the port is open to instead.
            ("a-laptop", 22, True, False, "tag:admin", 1),
            ("a-ghost", 443, False, False, "a-ghost", 0),
            # No rule can name a device with neither, which refuses it nothing.
            ("a-nameless", 443, False, False, "no user or tag", 0),
        ):
            with self.subTest(asker=asker, port=port):
                verdict = may_reach(asker, "a-server", port)
                self.assertEqual((verdict.known, verdict.allowed, len(verdict.rules)), (known, allowed, rules))
                self.assertIn(said, verdict.detail)

    def test_a_refusal_offers_the_grant_that_would_allow_it_and_a_gap_none(self):
        grant = {"src": ["tag:office"], "dst": ["tag:server"], "ip": ["tcp:22"]}
        self.assertEqual(proposed_grant("a-laptop", "a-server", 22), grant)
        self.assertEqual(proposed_grant("a-ghost", "a-server", 443), {})

    def test_a_device_the_policy_names_by_an_alias_is_admitted_by_that_name(self):
        """Naming a machine is stricter than naming whoever is signed in on it.
        Read as a user and some tags alone, such a grant would be no grant at all."""

        known = {
            "a-laptop": Device(name="a-laptop", user="someone@example", aliases=("laptop", "laptop-v6")),
            "a-server": Device(name="a-server", reach=({"port": 443, "who": ("laptop",)},)),
        }

        verdict = may_reach("a-laptop", "a-server", 443, known)

        self.assertEqual((verdict.allowed, verdict.via), (True, ("laptop",)), verdict.detail)


class SpokenAsDevicesTests(TestCase):
    """A person reads devices, not the policy's per-address aliases."""

    def _known(self):
        return {
            "a-laptop": Device(name="a-laptop", addresses=("100.64.0.9",), aliases=("laptop", "laptop-v6")),
            "a-server": Device(name="a-server", addresses=("100.64.0.10",), aliases=("server", "server-v6")),
        }

    def test_both_aliases_of_a_device_are_that_device_once(self):
        owners = alias_owners(self._known())

        self.assertEqual(
            as_devices(("laptop", "laptop-v6", "group:household"), owners),
            ("a-laptop", "group:household"),
        )

    def test_destinations_become_one_port_list_per_device(self):
        owners = alias_owners(self._known())

        self.assertEqual(
            by_device(("server-v6:443", "server:53", "server-v6:53", "server:22"), owners),
            ("a-server: 22, 53, 443",),
        )
        self.assertEqual(by_device(("autogroup:internet",), owners), ("autogroup:internet",))


class StableIdTests(TestCase):
    def test_a_device_at_an_address_carries_the_stable_id_the_sweep_read(self):
        a_tailnet({**a_device("laptop"), "node_id": "nLAPTOP", "public_key": "nodekey:1", "addresses": ["192.0.2.7"]})

        found = device_at("192.0.2.7")

        self.assertIsNotNone(found)
        self.assertEqual(found.node_id, "nLAPTOP")

    def test_two_devices_reporting_one_hostname_stay_two(self):
        """Phones report "localhost", so each is told apart by the tailnet's own
        name for it, and its page joins its own reading alone."""

        a_tailnet(
            *(
                {
                    **a_device("localhost"),
                    "node_id": f"n-{number}",
                    "dns_name": f"phone-{number}.example.ts.net",
                    "addresses": [f"192.0.2.{number}"],
                }
                for number in (1, 2)
            )
        )

        for number in (1, 2):
            with self.subTest(number=number):
                found = machine(f"phone-{number}")
                self.assertEqual(found.addresses, (f"192.0.2.{number}",))
                joined = readings().records(TailnetDeviceRecord, found.subject)
                self.assertEqual([record.node_id for record in joined], [f"n-{number}"])


class PolicyAllowingTests(SimpleTestCase):
    """The policy amended to allow one path, and nothing beside it."""

    def allowing(self, policy):
        return json.loads(policy_allowing(json.dumps(policy), source="tag:watcher", target="tag:web", port=443))

    def test_the_path_is_granted_to_the_port_alone_and_once(self):
        def grant(source, *ports):
            return {"src": [source], "dst": ["tag:web"], "ip": list(ports)}

        other, mine = grant("tag:other", "tcp:443"), grant("tag:watcher", "tcp:443")
        for held, amended in (
            ([other], [other, mine]),
            ([grant("tag:watcher", "tcp:22")], [grant("tag:watcher", "tcp:22", "tcp:443")]),
            ([mine], [mine]),
        ):
            with self.subTest(held):
                self.assertEqual(self.allowing({"grants": held})["grants"], amended)

    def test_only_a_policy_test_that_denies_the_path_accepts_it_now(self):
        watcher = {"src": "tag:watcher"}
        unrelated = (
            {"src": "tag:other", "deny": ["tag:web:443"]},
            {**watcher, "proto": "udp", "deny": ["tag:web:443"]},
            {**watcher, "deny": ["tag:web:22"]},
        )
        for held, amended in (
            (
                {**watcher, "deny": ["tag:web:443", "tag:db:5432"], "accept": ["tag:web:80"]},
                {**watcher, "deny": ["tag:db:5432"], "accept": ["tag:web:80", "tag:web:443"]},
            ),
            # Left denying nothing, it loses its deny list.
            ({**watcher, "deny": ["tag:web:443"], "accept": ["tag:web:443"]}, {**watcher, "accept": ["tag:web:443"]}),
            *((test, test) for test in unrelated),
        ):
            with self.subTest(held):
                self.assertEqual(self.allowing({"tests": [held]})["tests"], [amended])
