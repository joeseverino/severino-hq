"""Where a proxy sends requests is one value, never configuration of its own."""

from django.test import SimpleTestCase

from hq.domains.control_plane.providers import validate_spec


class ForwardValueTests(SimpleTestCase):
    def test_a_proxy_host_forwards_to_a_name_or_an_address_alone(self):
        def forwards(host):
            written = {"domain_names": ["a.example.com"], "forward_scheme": "http", "forward_port": 80}
            return validate_spec("npm.proxy_host", written | {"forward_host": host})["forward_host"]

        for host in ("192.0.2.10", "app", "app.example.com", "2001:db8::10", "[2001:db8::10]", "::1"):
            with self.subTest(host=host):
                self.assertEqual(forwards(host), host)
        for host in ('app"; return 200; set $x "', "app;", "app\n", "app:80", "$host", "app/x", "2001:db8::1;", "[::1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                forwards(host)
