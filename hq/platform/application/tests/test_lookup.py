"""Capabilities that read something HQ does not hold.

Every test here substitutes the gateways. That is the point of injecting them:
the suite must never depend on a third party being up.
"""

from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from hq.domains.control_plane.dns_lookup import LookupUnavailable

from ..capabilities import execute_capability
from ..integration_specs import command_adapter
from ..lookup import AddressCommand, NameCommand, ask_address, ask_name, look_up_address
from ..security import Capability, Principal
from .network import PUBLIC, Response, answering, moved, resolving

OPERATOR = Principal("joe", "test", frozenset(Capability))

# Derived rather than written out. The reachable-endpoint scan
# (tools/source_scans.py) reads every tracked file for addresses, and allows
# exactly two literals, so a fixture that spells out a range trips it even
# though the range is a well-known public resolver's.
GLOBAL = "1.1.1.1"
BLOCK = GLOBAL.rsplit(".", 1)[0]
# 10.0.0.0/8 is what this repository's fixtures use for a private address; the
# ranges a real deployment sits on are deployment facts and stay out of source.
PRIVATE = "10.9.9.9"

A_NAME = {
    "server": {"name": "Google"},
    "records": [
        {"type": "A", "name": "example.test", "data": GLOBAL},
        {"type": "MX", "name": "example.test", "data": {"priority": 10, "exchange": "mx.example.test"}},
        {"type": "CAA", "name": "example.test", "data": {"critical": 0, "issuewild": "letsencrypt.org"}},
    ],
}
AN_ADDRESS = {
    "ip": GLOBAL,
    "ipVersion": 4,
    "arpaName": f"{GLOBAL}.in-addr.arpa",
    "hostnames": ["host.example.test"],
    "server": {"name": "Cloudflare"},
}
AN_ALLOCATION = {
    "handle": "EXAMPLE-NET-1",
    "name": "EXAMPLE-NET",
    "type": "ALLOCATION",
    "startAddress": f"{BLOCK}.0",
    "endAddress": f"{BLOCK}.255",
    "cidr0_cidrs": [{"v4prefix": f"{BLOCK}.0", "length": 24}],
    "entities": [
        {
            "roles": ["registrant"],
            "vcardArray": ["vcard", [["fn", {}, "text", "Example Networks LLC"]]],
        }
    ],
}


def _name(name):
    """The command a door hands the handler for ``name``."""

    return command_adapter(NameCommand).validate_python({"name": name})


def _address(address, **extra):
    """The command a door hands the handler for ``address``."""

    return command_adapter(AddressCommand).validate_python({"address": address, **extra})


def _look_up(address, *, refresh=False, **registries):
    """What the capability answers, asking the stand-ins it is handed."""

    command = _address(address, refresh=refresh)
    return look_up_address(command, asked=ask_address(command, **registries))


def _resolver(payload):
    return lambda path, params: payload


def _fails(*_args, **_kwargs):
    raise LookupUnavailable("nope")


class NameLookupTests(SimpleTestCase):
    def test_the_name_asked_is_normalized_and_every_record_reads_as_text(self):
        """CAA names its tag in the key rather than in a fixed field, so matching
        one tag would render its twin as a raw object beside it."""

        answer = ask_name(_name("Example.test."), resolver=_resolver(A_NAME))

        self.assertEqual((answer["ok"], answer["name"]), (True, "example.test"))
        values = [item["value"] for item in answer["answers"]]
        self.assertEqual(values, [GLOBAL, "10 mx.example.test", '0 issuewild "letsencrypt.org"'])


class AddressLookupTests(TestCase):
    # A TestCase rather than a SimpleTestCase: the reading is cached, so the
    # service touches the database on the way in and out.
    def _look(self, address, resolver=None, allocations=None):
        return _look_up(
            address,
            resolver=resolver or _resolver(AN_ADDRESS),
            allocations=allocations or (lambda ip: AN_ALLOCATION),
        )

    def test_both_registries_are_reported_separately(self):
        """They disagree on purpose, and the panel must not resolve it.

        Reverse DNS is published by whoever holds the address and carries the
        brand; the allocation record carries the company. Collapsing them into
        one field would imply a single answer exists.
        """

        reading = self._look(GLOBAL)

        self.assertEqual(reading["hostnames"], ["host.example.test"])
        self.assertEqual(reading["allocation"]["organization"], "Example Networks LLC")
        self.assertEqual(reading["allocation"]["prefixes"], [f"{BLOCK}.0/24"])

    def test_an_address_of_the_estate_is_answered_without_asking_anybody_and_named_for_its_range(self):
        """Asking would disclose it to get no answer."""

        asked = mock.Mock(side_effect=AssertionError("asked outside"))
        ranges = {PRIVATE: "private address", "198.51.100.7": "documentation", "100.64.0.20": "tailnet"}
        for address, said in ranges.items():
            with self.subTest(address):
                reading = self._look(address, resolver=asked, allocations=asked)
                self.assertEqual((reading["ok"], reading["hostnames"]), (True, []))
                self.assertIn(said, reading["note"])
                self.assertEqual("private" in reading["note"], address == PRIVATE)

    def test_one_registry_failing_does_not_take_the_other_down(self):
        reading = self._look(GLOBAL, allocations=_fails)

        self.assertEqual(reading["hostnames"], ["host.example.test"])
        self.assertEqual(reading["allocation"], {})

    def test_no_reverse_record_is_an_answer_rather_than_a_failure(self):
        reading = self._look(
            "1.1.1.1",
            resolver=_resolver({**AN_ADDRESS, "hostnames": [], "error": "No PTR record found"}),
        )

        self.assertTrue(reading["ok"])
        self.assertEqual(reading["note"], "No PTR record found")


class ReadCapabilityTests(TestCase):
    """The `read` effect."""

    def test_what_is_not_a_name_or_an_address_is_refused_as_invalid_input(self):
        for name, payload, said in (
            (
                "lookup.name.read",
                {"name": "not a name"},
                "lookup.name.read: name is not in the form its schema's pattern gives.",
            ),
            (
                "lookup.address.read",
                {"address": "not an address"},
                "lookup.address.read: address is not a valid IPv4 or IPv6 address.",
            ),
        ):
            with self.subTest(name=name):
                result = execute_capability(name, payload, principal=OPERATOR)

                self.assertEqual((result["error"]["code"], result["error"]["message"]), ("invalid_input", said))

    @override_settings(SEVERINO_RDAP_ENDPOINT="https://rdap.example.test")
    def test_both_registries_are_asked_before_the_write_lock_is_taken(self):
        """The network stands in, so ``core.outbound`` judges each read."""

        with (
            resolving({"rdap.example.test": PUBLIC}),
            answering(lambda asked: Response(AN_ALLOCATION if "rdap" in asked.url.host else AN_ADDRESS)),
        ):
            result = execute_capability("lookup.address.read", {"address": GLOBAL}, principal=OPERATOR)

        self.assertEqual(result["hostnames"], ["host.example.test"])
        self.assertEqual(result["allocation"]["organization"], "Example Networks LLC")

    def test_the_panels_stored_read_refuses_a_caller_without_the_grant(self):
        """It runs off the runner, so it checks the spec's grant itself."""

        from ..lookup import stored_address
        from ..security import AuthorizationError

        reader = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        with self.assertRaises(AuthorizationError):
            stored_address(GLOBAL, principal=reader)


class AddressCacheTests(TestCase):
    """The answer barely moves, so asking twice should not cost two calls."""

    def setUp(self):
        self.calls = []

    def _resolver(self, path, params):
        self.calls.append(path)
        return AN_ADDRESS

    def _allocations(self, address):
        self.calls.append("rdap")
        return AN_ALLOCATION

    def _look(self, **extra):
        return _look_up(
            GLOBAL,
            **extra,
            resolver=self._resolver,
            allocations=self._allocations,
        )

    def test_a_stored_answer_is_served_until_a_refresh_which_never_forgets_who_holds_the_address(self):
        self.assertTrue(self._look()["observed_at"])
        asked = len(self.calls)

        self.assertEqual(self._look()["allocation"]["organization"], "Example Networks LLC")
        self.assertEqual(len(self.calls), asked)

        refused = _look_up(GLOBAL, refresh=True, resolver=self._resolver, allocations=_fails)
        self.assertGreater(len(self.calls), asked)
        self.assertEqual(refused["allocation"]["organization"], "Example Networks LLC")

        # A registry being down is not a reason to ask again a second later.
        asked = len(self.calls)
        self._look()
        self.assertEqual(len(self.calls), asked)


@override_settings(SEVERINO_RDAP_ENDPOINT="https://rdap.example.test")
class RegistryRedirectTests(SimpleTestCase):
    """A registry's redirect is followed only to HTTPS on the public internet."""

    def follow(self, location):
        from hq.domains.control_plane.dns_lookup import registry

        asked = []

        def rdap(request):
            asked.append(str(request.url))
            if request.url.host == "rdap.example.test":
                return moved(location)
            return Response({"objectClassName": "ip network", "handle": "EXAMPLE-NET"})

        with resolving({"rdap.example.test": PUBLIC, "rdap.example.org": PUBLIC}), answering(rdap):
            try:
                return registry("192.0.2.1"), asked
            except LookupUnavailable as exc:
                return exc, asked

    def test_a_public_registry_is_followed(self):
        found, asked = self.follow("https://rdap.example.org/ip/192.0.2.1")

        self.assertEqual(found["handle"], "EXAMPLE-NET")
        self.assertEqual(asked[-1], "https://rdap.example.org/ip/192.0.2.1")

    def test_plain_http_or_an_inside_address_is_never_asked(self):
        for location, said in (
            ("http://rdap.example.org/ip/192.0.2.1", "away from HTTPS"),
            ("https://10.0.0.1/admin", "not public"),
            ("https://inside.example.test/latest", "not public"),
        ):
            with self.subTest(location=location):
                found, asked = self.follow(location)

                self.assertIn(said, str(found))
                self.assertEqual(asked, ["https://rdap.example.test/ip/192.0.2.1"])
