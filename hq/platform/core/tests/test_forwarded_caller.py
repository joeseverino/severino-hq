"""Who sent a request, over which scheme, and whether their network is served at all.

Every request passes `ForwardedCaller` (hq/config/asgi.py) before any route,
so this runs requests through the application's own middleware list, and asks
the application itself who it serves.
"""

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.test import SimpleTestCase, override_settings

from hq.platform.core.network import client_ip, parse_ip, socket_peer, strict_host, trusted_proxies

PROXY = "10.0.0.5"
TAILNET_CALLER = "100.64.0.1"
STRANGER = "203.0.113.9"


def _seen(peer: str, headers: dict[str, str]) -> ASGIRequest:
    """The request Django is handed for one from ``peer``, through asgi.py's own middleware list."""

    import httpx2
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from hq.config.asgi import application

    seen = {}

    async def capture(scope, receive, send):
        seen.update(scope)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def run():
        composed = Starlette(routes=[Mount("/", app=capture)], middleware=application.user_middleware)
        transport = httpx2.ASGITransport(app=composed, client=(peer, 50000))
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.get("/", headers=headers)

    async_to_sync(run)()
    return ASGIRequest(seen, None)


@override_settings(SEVERINO_TRUSTED_PROXIES=[PROXY, "*"])
class ForwardedCallerTests(SimpleTestCase):
    def test_only_a_trusted_proxy_names_the_caller_or_its_scheme(self):
        # The peer, what it sent, and who HQ believes called over which scheme.
        # "*" in the setting is no network, so it trusts no one.
        cases = (
            (PROXY, {"X-Forwarded-For": TAILNET_CALLER, "X-Forwarded-Proto": "https"}, TAILNET_CALLER, True),
            (STRANGER, {"X-Forwarded-For": TAILNET_CALLER, "X-Forwarded-Proto": "https"}, STRANGER, False),
            # Everything left of the last hop no proxy vouches for is the caller's own text.
            (PROXY, {"X-Forwarded-For": f"{TAILNET_CALLER}, {STRANGER}:41641"}, STRANGER, False),
            # A client's header never names the socket's peer.
            (STRANGER, {"Hq-Socket-Peer": PROXY, "X-Forwarded-For": TAILNET_CALLER}, STRANGER, False),
        )
        for peer, headers, caller, secure in cases:
            with self.subTest(peer=peer, headers=headers):
                request = _seen(peer, headers)
                self.assertEqual((client_ip(request), socket_peer(request)), (caller, peer))
                self.assertIs(request.is_secure(), secure)


def _answered(peer: str, path: str):
    """What the whole application answers ``peer`` at ``path``."""

    import httpx2

    from hq.config.asgi import application

    async def run():
        transport = httpx2.ASGITransport(app=application, client=(peer, 50000))
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.get(path)

    return async_to_sync(run)()


class ServedNetworksTests(SimpleTestCase):
    """The tailnet and loopback are served, and everyone else is told nothing, wherever they ask."""

    # A page of Django's, the form a stranger would guess at, the one endpoint
    # that takes an anonymous post, and what is mounted beside Django.
    PATHS = ("/health/live/", "/accounts/login/", "/csp-report/", "/static/absent.css")

    def test_a_network_not_served_is_refused_everywhere_and_told_nothing(self):
        # A private network holds whatever a guest joined, so a private address is a stranger too.
        for peer in (STRANGER, "10.9.9.9", "172.20.4.4", "192.168.0.0", "not-an-address"):
            for path in self.PATHS:
                with self.subTest(peer=peer, path=path):
                    answer = _answered(peer, path)

                    self.assertEqual(answer.status_code, 403)
                    # A person on a private network is told what lets it in, an outsider nothing.
                    told = "sudo hq-host install --network" in answer.text
                    self.assertEqual(told, peer in {"10.9.9.9", "172.20.4.4", "192.168.0.0"})
                    self.assertEqual(answer.text == "Forbidden.", not told)
                    self.assertEqual(answer.headers["content-type"], "text/plain; charset=utf-8")
                    # Not even that person learns which networks are, or which address was judged.
                    for held in (peer, *settings.SEVERINO_TRUSTED_NETWORKS):
                        self.assertNotIn(held, answer.text)

    def test_the_tailnet_loopback_and_a_network_the_deployment_names_are_served(self):
        for peer in ("127.0.0.1", TAILNET_CALLER, "fd7a:115c:a1e0::1"):
            for path, status in (("/health/live/", 200), ("/static/absent.css", 404)):
                with self.subTest(peer=peer, path=path):
                    self.assertEqual(_answered(peer, path).status_code, status)
        with override_settings(SEVERINO_TRUSTED_NETWORKS=["10.9.9.0/24"]):
            self.assertEqual(_answered("10.9.9.9", "/health/live/").status_code, 200)


class ReadingTests(SimpleTestCase):
    def test_an_address_is_read_without_its_port_and_nonsense_is_none(self):
        cases = {
            "10.0.0.4:53812": "10.0.0.4",
            "[::1]:8000": "::1",
            "fd7a:115c:a1e0::1": "fd7a:115c:a1e0::1",
            "not-an-address": "None",
            "": "None",
        }
        self.assertEqual({value: str(parse_ip(value)) for value in cases}, cases)

    def test_a_host_header_names_its_host_and_a_malformed_one_names_none(self):
        cases = {
            "hq.example.com": "hq.example.com",
            "HQ.Example.com.": "hq.example.com",
            "hq.example.com:8443": "hq.example.com",
            "192.0.2.4:80": "192.0.2.4",
            "[2001:db8::1]": "2001:db8::1",
            "[2001:db8::1]:8443": "2001:db8::1",
            "2001:db8::1": "2001:db8::1",
            "[2001:db8::1": "",
            "[2001:db8::1]x": "",
            "[2001:db8::1]:": "",
            "hq.example.com:": "",
            "hq.example.com:https": "",
            "": "",
        }
        self.assertEqual({value: strict_host(value) for value in cases}, cases)

    @override_settings(SEVERINO_TRUSTED_PROXIES=["198.51.100.0/24", "198.51.100.0/33-typo"])
    def test_a_configured_entry_that_is_no_network_is_left_out_and_said(self):
        with self.assertLogs("severino.network", "WARNING") as logged:
            self.assertEqual(trusted_proxies(), ["198.51.100.0/24"])

        (said,) = logged.output
        self.assertIn("198.51.100.0/33-typo", said)
