"""/api/mcp/ and its metadata answer as the MCP authorization spec says: a 401 or
403 a client can act on, where to sign in, and the network gates before both.

Who a token is belongs to ``api.tests.test_token_claims``, which asks both doors.
"""

from unittest import mock
from urllib.parse import urlsplit
from urllib.request import parse_http_list, parse_keqv_list

import httpx2
from asgiref.sync import async_to_sync
from django.test import TestCase
from mcp.client.auth.utils import build_protected_resource_metadata_discovery_urls
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.shared.auth_utils import check_resource_allowed, resource_url_from_server_url
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Mount

from hq.config.asgi import MCP_DOOR, admit_agent, application, mcp_application, mcp_metadata
from hq.domains.control_plane.provider_adapters.pocket_id import ROLE_SCOPES
from hq.platform.api.tests.doors import AGENT_ADDRESS, at_the_door
from hq.platform.api.tests.tokens import ISSUER, RESOURCE, _token
from hq.platform.application import agent_admission
from hq.platform.application.security import agent_grant, operator_capabilities
from hq.platform.core.models import AgentIdentity, AuditLog

from ..security import MCPBoundary, ResourceMetadata, TailnetGate, metadata_paths, token_scopes

HOST = "a-docker-host"
IPV6_HOST = "fd7a:115c:a1e0::20"
AGENT_ORIGIN = "https://agent.example.com"
SIGN_IN = str(build_resource_metadata_url(AnyHttpUrl(RESOURCE)))
GATE = TailnetGate(
    allowed_hosts=(HOST, IPV6_HOST),
    allowed_networks=("100.64.0.0/10", "fd7a:115c:a1e0::/48"),
    allowed_origins=(AGENT_ORIGIN,),
)
METADATA = ResourceMetadata(gate=GATE, resource=RESOURCE, authorization_server=ISSUER)


def _door(*, gate=GATE, admit=admit_agent):
    """The door in front of an application that answers whatever reaches it with a 204."""

    return MCPBoundary(Response(status_code=204), gate=gate, resource=RESOURCE, admit=admit)


def _asked(door, *, method="POST", bearer=None, client=AGENT_ADDRESS, host=HOST, origin=None):
    """One request to ``door``: its status, and its JSON body when it has one."""

    sent = {"Host": host, "Authorization": bearer and f"Bearer {bearer}", "Origin": origin}

    async def run():
        transport = httpx2.ASGITransport(app=Starlette(routes=[Mount("/", app=door)]), client=(client, 50000))
        async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as asking:
            headers = {name: value for name, value in sent.items() if value is not None}
            return await asking.request(method, "/", headers=headers)

    return async_to_sync(run)()


def _challenge(response):
    scheme, _, rest = response.headers["www-authenticate"].partition(" ")
    return scheme, parse_keqv_list(parse_http_list(rest))


class ChallengeTests(TestCase):
    def setUp(self):
        at_the_door(self)

    def test_an_unauthenticated_request_is_told_where_to_sign_in(self):
        for bearer in (None, "not-a-token"):
            with self.subTest(bearer=bearer):
                response = _asked(_door(), bearer=bearer)

                scheme, challenge = _challenge(response)
                self.assertEqual((response.status_code, scheme), (401, "Bearer"))
                self.assertEqual(response.json()["error"], "invalid_token")
                # RFC 6750 section 3.1: a request that sent no token is told no error.
                self.assertEqual(challenge.get("error"), "invalid_token" if bearer else None)
                self.assertEqual(challenge["resource_metadata"], SIGN_IN)
                # A client asks first for the scope a 401 names, so a narrower one would cap every sign-in.
                if named := challenge.get("scope"):
                    self.assertEqual(set(named.split()), set(token_scopes()))
                # The admission hears of it, with the address it came from.
                row = AuditLog.objects.filter(action=AuditLog.Action.DENIED).latest("pk")
                self.assertEqual(row.metadata["source"], AGENT_ADDRESS)

    def test_a_verified_token_granting_nothing_is_told_the_scope_it_needs_and_listed_refused(self):
        response = _asked(_door(), bearer=_token(scope=""))

        _, challenge = _challenge(response)
        self.assertEqual((response.status_code, response.json()["error"]), (403, "insufficient_scope"))
        self.assertEqual((challenge["error"], challenge["scope"]), ("insufficient_scope", "read"))
        self.assertEqual(challenge["resource_metadata"], SIGN_IN)
        self.assertEqual(AgentIdentity.objects.get(client_id="example-automation").granted, [])

    def test_a_door_that_cannot_admit_admits_nobody(self):
        """No way to authenticate is off, and an admission that fails is no admission, never a weaker way in."""

        good = _token(scope="read")
        self.assertEqual(_asked(_door(), bearer=good).status_code, 204)
        for off in (_door(admit=None), _door(gate=TailnetGate(allowed_hosts=(), allowed_networks=("100.64.0.0/10",)))):
            self.assertEqual(_asked(off, bearer=good).status_code, 404)
        with (
            mock.patch.object(agent_admission, "admit", side_effect=RuntimeError("database locked")),
            self.assertLogs("severino.mcp", "WARNING") as logged,
        ):
            self.assertEqual(_asked(_door(), bearer=good).status_code, 401)
        self.assertIn("mcp.token.unadmitted", [record.event for record in logged.records])


class GateTests(TestCase):
    """HQ's own network gates, before the admission is asked and before the metadata is read."""

    def test_the_gates_let_through_a_tailnet_peer_at_an_allowed_host_from_no_foreign_origin(self):
        refused_host, refused_origin = (400, "invalid_host"), (403, "invalid_origin")
        cases = (
            *(({"host": host}, None) for host in (HOST, f"{HOST}:8000", "A-Docker-Host.", f"{HOST}:443")),
            ({"client": "fd7a:115c:a1e0::10", "host": f"[{IPV6_HOST}]:8000"}, None),
            ({"origin": AGENT_ORIGIN}, None),
            ({"client": "192.0.2.10"}, (404, "not_found")),
            *(
                ({"host": host}, refused_host)
                for host in ("hq.example.com", f"{HOST}:abc", f"{HOST}:8000/x", f"{HOST}.example", "")
            ),
            *(
                ({"origin": origin}, refused_origin)
                for origin in (f"{AGENT_ORIGIN}:8443", "https://evil.example", "null")
            ),
        )
        asked = mock.AsyncMock(return_value=agent_admission.MISSING)
        for sent, refused in cases:
            with self.subTest(sent):
                asked.reset_mock()
                door, metadata = _asked(_door(admit=asked), **sent), _asked(METADATA, method="GET", **sent)
                if refused is None:
                    self.assertEqual((door.status_code, metadata.status_code), (401, 200))
                    asked.assert_awaited_once()
                else:
                    for response in (door, metadata):
                        self.assertEqual((response.status_code, response.json()["error"]), refused)
                    asked.assert_not_called()


class MetadataTests(TestCase):
    def test_it_names_the_provider_the_audience_and_all_an_agent_may_be_granted(self):
        body = _asked(METADATA, method="GET").json()

        # Exactly as written, since a token's `aud` is compared with it as a string.
        self.assertEqual((body["resource"], body["authorization_servers"]), (RESOURCE, [ISSUER]))
        # A sign-in asks for what is listed, and the identity provider refuses
        # one asking for less than a refusal tells a person to grant. The two
        # besides are the scopes whose claims say the person's role.
        grantable = agent_grant(str(name) for name in operator_capabilities())
        self.assertEqual(set(body["scopes_supported"]), {*grantable, *ROLE_SCOPES})

    def test_it_is_off_without_a_resource_and_read_only(self):
        unnamed = ResourceMetadata(gate=GATE, resource="", authorization_server=ISSUER)
        self.assertEqual(_asked(unnamed, method="GET").status_code, 404)
        self.assertEqual(_asked(METADATA).status_code, 405)

    def test_it_is_where_an_mcp_client_looks_with_a_challenge_and_without(self):
        """Else the client signs in at HQ's own address, which serves no sign-in."""

        for resource in (RESOURCE, f"{RESOURCE}/", f"{RESOURCE}/mcp", "https://hq.example.test:8443"):
            with self.subTest(resource=resource):
                told = str(build_resource_metadata_url(AnyHttpUrl(resource)))
                self.assertIn(urlsplit(told).path, metadata_paths(resource, MCP_DOOR))
        (mount,) = [route for route in application.routes if getattr(route, "app", None) is mcp_application]
        self.assertEqual(mount.path, MCP_DOOR)
        served = {route.path for route in application.routes if getattr(route, "endpoint", None) is mcp_metadata}
        for door in (MCP_DOOR, f"{MCP_DOOR}/"):
            for url in build_protected_resource_metadata_discovery_urls(None, f"https://hq.example.test{door}"):
                with self.subTest(url=url):
                    self.assertIn(urlsplit(url).path, served)

    def test_one_audience_covers_both_agent_doors(self):
        served = resource_url_from_server_url(f"https://hq.example.test{MCP_DOOR}/")
        self.assertTrue(check_resource_allowed(served, RESOURCE))
