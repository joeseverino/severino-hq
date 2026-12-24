"""Where a proxy sends requests is one value, never configuration of its own."""

from django.test import SimpleTestCase

from hq.domains.control_plane.providers import validate_spec

# Each would close the route's block and open another: a second site serving
# the edge's filesystem, or an import of a file on the edge.
INJECTED_UPSTREAMS = (
    "app:8080\n}\n:8443 {\n\tfile_server browse {\n\t\troot /\n\t}",
    "app:8080 {",
    "app:8080\r\nimport /etc/passwd",
    "app:8080 app:9090",
    '"app:8080"',
)
INJECTED_DOMAINS = (
    "a.example.com\n}\n:9000 {\n\trespond hi",
    "a.example.com {",
    "a.example.com, b.example.com",
)


class RouteValueTests(SimpleTestCase):
    def test_ordinary_routes_are_accepted(self):
        for domain, upstream in (
            ("app.example.com", "app:8080"),
            ("*.example.com", "127.0.0.1:8000"),
            ("app.example.com", "http://app:3000"),
            ("app.example.com", "https://origin.example.com"),
        ):
            with self.subTest(domain=domain, upstream=upstream):
                spec = validate_spec(
                    "caddy.route", {"connection_ref": "example-edge", "domain": domain, "upstream": upstream}
                )
                self.assertEqual(spec["upstream"], upstream)

    def test_an_upstream_that_would_write_directives_is_refused(self):
        for upstream in INJECTED_UPSTREAMS:
            with self.subTest(upstream=upstream), self.assertRaises(ValueError):
                validate_spec(
                    "caddy.route", {"connection_ref": "example-edge", "domain": "a.example.com", "upstream": upstream}
                )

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

    def test_a_domain_that_would_write_directives_is_refused(self):
        for domain in INJECTED_DOMAINS:
            with self.subTest(domain=domain), self.assertRaises(ValueError):
                validate_spec(
                    "caddy.route", {"connection_ref": "example-edge", "domain": domain, "upstream": "app:8080"}
                )

    def test_a_connection_no_renderer_could_file_is_refused(self):
        for ref in ("-oProxyCommand=x", "../edge", "edge host"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                validate_spec("caddy.route", {"connection_ref": ref, "domain": "a.example.com", "upstream": "app:8080"})
        self.assertEqual(
            validate_spec("caddy.route", {"domain": "a.example.com", "upstream": "app:8080"})["connection_ref"], ""
        )
