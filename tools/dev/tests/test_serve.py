"""A development server on loopback answers on both stacks, and on nothing past loopback."""

import socket
from unittest import skipUnless

from django.test import SimpleTestCase

from tools.dev.serve import listeners


def answers(address: str, port: int) -> bool:
    with socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET) as client:
        client.settimeout(1)
        return client.connect_ex((address, port)) == 0


@skipUnless(socket.has_ipv6, "this machine has no IPv6 stack")
class ListenersTests(SimpleTestCase):
    def test_a_loopback_host_is_answered_on_both_stacks_at_one_port_and_nowhere_else(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # The address this machine's route out leaves from: a datagram socket's connect sends nothing.
            probe.connect(("192.0.2.1", 9))
            outside = probe.getsockname()[0]
        for host in ("127.0.0.1", "localhost"):
            bound = listeners(host, 0)
            for sock in bound:
                self.addCleanup(sock.close)
                sock.listen()
            (port,) = {sock.getsockname()[1] for sock in bound}
            with self.subTest(host=host):
                heard = [address for address in ("127.0.0.1", "::1", outside) if answers(address, port)]
                self.assertEqual(heard, ["127.0.0.1", "::1"])
