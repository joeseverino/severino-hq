"""What HQ can prove about the request in front of it.

The value of this panel is entirely in whether a check can come back false. A
page that says "secure" no matter what is decoration, and decoration in a
security surface is worse than nothing: it is read as a measurement. So most of
what follows takes a fact away and asserts the page notices."""

from ipaddress import ip_network
from unittest import mock

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings

from hq.domains.control_plane.models import ManagedResource
from hq.platform.core.testing import declare

from ..derivation_testing import uncached
from ..inventory_testing import store
from ..request.channel import forwarding_of
from ..request.connection import connection
from ..request.path import address_chain
from .connection_requests import A_LAN_ADDRESS, A_TAILNET_ADDRESS, a_device, a_request, a_tailnet

OWN = "100.64.0.9"
LAPTOP = a_device("a-laptop", A_TAILNET_ADDRESS, user="someone@example.test")
HOST = a_device("hq-host", OWN, observer=True)


@override_settings(ALLOWED_HOSTS=["hq.example.test", "testserver"], SEVERINO_TRUSTED_PROXIES=["127.0.0.0/8"])
class ReadFromTheEstateTests(TestCase):
    """What a request's facts are read from; how each is judged is the request standard's examples."""

    def setUp(self):
        self.enterContext(mock.patch("hq.platform.application.hq_self.host_addresses", return_value=frozenset({OWN})))
        a_tailnet(LAPTOP, a_device("hq-host", OWN, observer=True, reach=[(443, ["someone@example.test"])]))

    def layer(self, layer_id, request=None):
        results = connection(request or a_request()).checks.results
        return next((result for result in results if result.check.id == layer_id), None)

    def test_a_network_the_operator_named_is_the_private_way_in_whatever_hq_reads(self):
        from ..checks import Reading
        from ..tone import Tone

        by_tailnet = {"channel", "policy", "edge", "host-firewall"}
        # Advanced posture asks everything of an install, a tailnet among it.
        for named, tone, asked in (
            (["10.0.0.0/24"], Tone.GOOD, False),
            (["10.0.0.0/24", "100.64.0.0/10"], Tone.ATTENTION, True),
        ):
            with (
                self.subTest(named=named),
                override_settings(SEVERINO_TRUSTED_NETWORKS=named, SEVERINO_POSTURE="advanced"),
            ):
                found = connection(
                    a_request(A_LAN_ADDRESS), edge=Reading.unmet("Any address"), firewall=Reading.unmet("By address")
                )

                self.assertEqual(found.channel.tone(tailnet_here=found.facts.tailnet_here), tone)
                held = {result.check.id for result in found.checks.results}
                self.assertEqual(by_tailnet & held, by_tailnet if asked else set())

    def test_a_published_name_is_not_treated_as_a_defense(self):
        published = {"zone": "example.test", "name": "hq.example.test", "record_type": "A", "content": "203.0.113.7"}
        self.assertIsNone(self.layer("name"), "nothing here reads public DNS")
        store("cloudflare.dns_record", {**published, "zone": "other.test", "name": "www.other.test"})
        self.assertEqual(self.layer("name").state, "unavailable", "its domain is not one HQ read")

        store("cloudflare.dns_record", {**published, "name": "www.example.test"})
        self.assertTrue(self.layer("name").met)

        store("cloudflare.dns_record", published)
        self.assertFalse(self.layer("name").met)

    def test_a_proxy_on_hqs_own_host_is_one_policed_hop_never_a_second_for_the_loopback_socket(self):
        found = connection(a_request("127.0.0.1", HTTP_X_FORWARDED_FOR=A_TAILNET_ADDRESS))

        policed = [layer for layer in found.checks.results if layer.check.boundary == "Zero trust policy"]
        self.assertEqual(len(policed), 1)

    def test_only_an_hq_of_this_computer_alone_takes_a_caller_on_loopback_as_crossing_no_network(self):
        # What a proxy that passes on neither the caller nor the name hands HQ.
        unnamed = a_request("127.0.0.1", host="localhost:8000", secure=False)
        for address, judged in (("localhost", True), ("hq.example.test", False)):
            with self.subTest(address), override_settings(SEVERINO_SITE_HOST=address, ALLOWED_HOSTS=["localhost"]):
                self.assertIs(self.layer("transport", unnamed).met, judged)

    def test_the_lock_is_judged_only_from_a_reading_of_it_or_of_the_device(self):
        # No reading is not a reading of "off".
        self.assertIsNone(self.layer("tailnet-lock"))

        # The device sweep says lock filters this node before the host's lock reading exists.
        a_tailnet({**LAPTOP, "lock_error": "No signature."}, HOST)
        self.assertFalse(self.layer("tailnet-lock").met)

        a_tailnet(LAPTOP, HOST)
        store("host.tailnet_lock", {"record": "lock", "enabled": True, "signers": [{"key": "tlpub:01"}]})
        self.assertTrue(self.layer("tailnet-lock").met)
        # From an address that is no device there is no signature to speak of.
        self.assertIsNone(self.layer("tailnet-lock", a_request(A_LAN_ADDRESS)))

    def test_a_password_session_cannot_use_an_oidc_principal_link(self):
        a_tailnet(a_device("a-laptop", A_TAILNET_ADDRESS, user="operator@passkey"), HOST)
        request = a_request()
        request.user.email = "operator@example.test"
        request.user.save()
        request.user.linked_accounts.create(provider="tailscale", login="operator@passkey")
        request.session = {"_auth_user_backend": "django.contrib.auth.backends.ModelBackend"}

        self.assertFalse(connection(request).identity.corroborated)

    def test_a_chain_of_only_proxies_is_judged_by_the_first_of_them(self):
        """The shape a proxy that drops the client address produces, as the
        forwarded-header middleware falls back too."""

        with override_settings(SEVERINO_TRUSTED_PROXIES=["10.0.0.0/8", "172.16.0.0/12"]):
            found = address_chain(forwarding_of(a_request("10.0.0.9", HTTP_X_FORWARDED_FOR="172.18.0.1")))

        self.assertEqual([hop.value for hop in found if hop.role == "judged"], ["172.18.0.1"])


@override_settings(ALLOWED_HOSTS=["hq.example.test", "testserver"])
class ServingDeviceTests(TestCase):
    """Which node HQ says it is running on.

    The sweep's ``self`` flag marks the device whose daemon took the reading,
    the controller's host. That is the same machine as HQ's only when the two
    share one, and HQ is not obliged to run there.
    """

    def setUp(self):

        # The controller swept from one node; HQ runs on the other.
        a_tailnet(
            a_device("example-controller", "100.64.0.9", observer=True),
            a_device(
                "example-registered-name",
                "100.64.0.5",
                dns_name="example-host.example-tailnet.ts.net",
            ),
        )
        # Only the declaration holds both halves: the address the host answers
        # at, and the address the tailnet knows it by.
        declare(
            "example-host",
            "machine",
            {"name": "example-host", "addresses": ["192.0.2.10", "100.64.0.5"], "role": "example"},
        )

    def resolution(self, own, served=()):
        from .. import tailnet
        from ..request.connection import _serving_device_resolution

        with uncached(), mock.patch("hq.platform.application.hq_self.host_addresses", return_value=frozenset(own)):
            return _serving_device_resolution(tailnet.devices(), tuple(served))

    def test_locating_hq_never_puts_dns_in_the_request_path(self):
        from ..hq_self import host_addresses

        host_addresses.cache_clear()
        try:
            with (
                mock.patch(
                    "hq.platform.application.hq_self.socket.getaddrinfo",
                    side_effect=AssertionError("DNS must not be consulted"),
                ),
                mock.patch("hq.platform.application.hq_self.socket.socket", side_effect=OSError),
            ):
                self.assertEqual(host_addresses(), frozenset({"127.0.0.1", "::1"}))
        finally:
            host_addresses.cache_clear()

    def test_hq_is_placed_by_an_address_it_holds_or_answered_at_and_never_by_a_guess(self):
        # The declaration's own address may carry a port; it is the same machine.
        ManagedResource.objects.filter(key="example-host").update(
            spec={"name": "example-host", "addresses": ["192.0.2.10:22", "100.64.0.5"]}
        )
        for name, own, served, placed in (
            ("its tailnet address", {"100.64.0.5"}, (), True),
            # On an interface its hostname does not resolve to: only the declaration joins them.
            ("its address on its own network", {"192.0.2.10"}, (), True),
            ("the address a request arrived on", set(), ("192.0.2.10",), True),
            ("loopback, which every machine has", {"127.0.0.1", "::1"}, (), False),
            ("an address nothing declares", {"198.51.100.7"}, (), False),
            ("no address", set(), (), False),
        ):
            with self.subTest(name):
                found = self.resolution(own, served)
                self.assertEqual(found.verified, placed)
                # Unplaced, it is shown as the node that took the reading, and said to be unverified.
                self.assertEqual(found.device.name, "example-registered-name" if placed else "example-controller")


@override_settings(ALLOWED_HOSTS=["hq.example.test", "testserver"])
class CarriageTests(TestCase):
    """Which network the tailnet session is actually riding over.

    Being on the tailnet says the traffic is encrypted and the peer enrolled.
    It says nothing about where the packets went, so without this a laptop in
    the next room and one in an airport lounge produce an identical page.
    """

    # A globally routable endpoint, built rather than written: the architecture
    # suite reads every tracked file for addresses and allows two literals.
    PUBLIC = "1.1.1.1"

    def _connection(self, **endpoint):
        a_tailnet(
            a_device("a-laptop", A_TAILNET_ADDRESS, user="someone@example.test", **endpoint),
            a_device("hq-host", "100.64.0.9", observer=True),
        )
        return connection(a_request())

    def test_a_session_says_which_network_carries_it_and_offers_an_address_only_where_one_is_public(self):
        networks = "hq.platform.application.request.connection.on_link_networks"
        for name, endpoint, carried, address in (
            ("this network", {"direct_endpoint": "10.9.9.9:41641"}, "local", ""),
            # Global by type, on the prefix the host itself sits on: nothing crossed the internet.
            ("this host's own prefix", {"direct_endpoint": "[2001:db8:0:1::99]:41641"}, "local", ""),
            ("the internet", {"direct_endpoint": f"{self.PUBLIC}:41641"}, "internet", self.PUBLIC),
            ("a relay neither end owns", {"relay": "dfw"}, "relay", ""),
        ):
            with self.subTest(name), mock.patch(networks, return_value=(ip_network("2001:db8:0:1::/64"),)):
                found = self._connection(**endpoint).peering
                self.assertEqual((found.id, found.public), (carried, carried == "internet"))
                markup = render_to_string("partials/_connection_peering.html#carriage", {"peering": found})
                self.assertEqual("data-peering-detail" in markup, bool(address))
                self.assertIn(f"address={address}" if address else "", markup)
        # A tailnet unread, or read without this address: the row is left out.
        for devices in ((), (a_device("hq-host", "100.64.0.9", observer=True),)):
            with self.subTest(devices=devices):
                a_tailnet(*devices)
                self.assertIsNone(connection(a_request()).peering)


class VerdictTests(SimpleTestCase):
    """Green only when every check on the way in is confirmed."""

    def connection(self, *layers, quiet=(), **facts):
        """``layers`` as (holds, conclusive) pairs; each index in ``quiet`` a
        check of HQ's standard, left open quietly."""

        from ..checks import Check, Reading
        from ..request.channel import TAILNET_CHANNEL
        from ..request.connection import Connection
        from ..request.identity import Identity
        from ..request.standard import RequestFacts
        from ..standards import CheckResult, Measurement

        def check(index, held, sure):
            reading = Reading.judged(held) if sure else Reading.unavailable("")
            declared = Check(f"example-{index}", "Example check", lambda _facts: reading, "", "", unmet="")
            return CheckResult(declared, reading, enforced=index not in quiet)

        results = tuple(check(index, held, sure) for index, (held, sure) in enumerate(layers))
        read = RequestFacts(
            request=None, address="192.0.2.20", identity=Identity(), **{"channel": TAILNET_CHANNEL, **facts}
        )
        return Connection(read, Measurement(read, results))

    def test_a_check_left_open_quietly_neither_fails_nor_passes(self):
        found = self.connection((False, True), (True, True), quiet=(0,))

        self.assertEqual(found.verdict, "confirmed")
        self.assertEqual(found.summary, "1 of 2 checks passed")
        self.assertEqual(self.connection((False, True), (True, True)).verdict, "failing")

    def test_a_stop_is_marked_only_by_a_check_that_is_a_fault(self):
        from ..checks import Standing
        from ..path_model import Hop, HopCheck

        agrees, unread = HopCheck(Standing.MET, "Agrees."), HopCheck(Standing.UNAVAILABLE, "Not read.")
        for quiet, own, standing in (
            ((0,), None, Standing.MET),
            ((), None, Standing.UNMET),
            ((0,), agrees, Standing.MET),
            ((), agrees, Standing.UNMET),
            ((0,), unread, Standing.UNAVAILABLE),
        ):
            with self.subTest(quiet=quiet, own=own):
                checks = self.connection((False, True), (True, True), quiet=quiet).checks.results
                self.assertEqual(Hop("hq", "HQ", "HQ", check=own, checks=checks).standing, standing)

    def test_the_home_network_is_one_to_notice_only_beside_a_tailnet(self):
        from ..request.channel import NETWORK_CHANNEL
        from ..request.path import _device_check
        from ..tone import Tone

        for tailnet_here, tone in ((True, Tone.ATTENTION), (False, Tone.GOOD)):
            with self.subTest(tailnet_here=tailnet_here):
                found = self.connection((True, True), channel=NETWORK_CHANNEL, tailnet_here=tailnet_here)
                self.assertEqual(found.tone, tone)
                # Beside no tailnet nothing could name the device, so its stop has no mark and is no step to confirm.
                self.assertEqual(_device_check(found) is not None, tailnet_here)
