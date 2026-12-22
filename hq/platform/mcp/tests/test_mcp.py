import json
import tempfile
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects.models import Project
from hq.platform.application.history import near
from hq.platform.application.plugin_testing import offering
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.refusal_codes import Code
from hq.platform.application.resources import get_resource, list_resource
from hq.platform.application.security import (
    AuthorizationError,
    Capability,
    Principal,
    is_interactive,
    mcp_principal,
    operator_capabilities,
)
from hq.platform.application.tests.host_only import host_only
from hq.platform.application.tests.sentinel import (
    CONNECTION as SENTINEL_CONNECTION,
    READING as SENTINEL_READING,
    RESOURCE as SENTINEL_RESOURCE,
    SentinelMixin,
    plant_credentials,
)
from hq.platform.core.testing import declare

from .. import services
from ..security import MCPBoundary, TailnetGate
from ..server import mcp

TOKEN = "a" * 48


class SecretSettingsTests(SimpleTestCase):
    def test_secret_can_be_loaded_from_file(self):
        from hq.config.settings import env_secret

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text(f"{TOKEN}\n", encoding="utf-8")
            from unittest.mock import patch

            with patch.dict(
                "os.environ",
                {"TEST_MCP_TOKEN_FILE": str(path)},
                clear=False,
            ):
                self.assertEqual(env_secret("TEST_MCP_TOKEN"), TOKEN)

    def test_secret_rejects_file_and_environment_value_together(self):
        from unittest.mock import patch

        from hq.config.settings import env_secret

        with (
            patch.dict(
                "os.environ",
                {
                    "TEST_MCP_TOKEN": TOKEN,
                    "TEST_MCP_TOKEN_FILE": "/unused",
                },
                clear=False,
            ),
            self.assertRaisesRegex(RuntimeError, "Set only one"),
        ):
            env_secret("TEST_MCP_TOKEN")


# Every tool the server lists, and whether it only reads.
TOOLS = {
    "describe_capabilities": True,
    "describe_connections": True,
    "describe_resources": True,
    "execute_capability": False,
    "get_findings": True,
    "get_resource": True,
    "get_topology": True,
    "list_resource": True,
}


class ServiceTests(SentinelMixin, TestCase):
    """The tools themselves, called as an authenticated agent holding every grant.

    Bound explicitly: a tool reached with no caller is refused, and these tests
    are about the tools rather than the door.
    """

    def setUp(self):
        from ..identity import set_principal

        self.enterContext(set_principal(mcp_principal()))

    def test_registered_tools_are_async_safe(self):
        async def call_health():
            tool = mcp.tools.get("list_resource")
            return await tool.call({"name": "health"})

        result = async_to_sync(call_health)()

        self.assertIn("projects", {item["resource"] for item in result["items"]})

    def test_project_detail_returns_safe_relationships_only(self):
        project = Project.objects.create(name="HQ MCP", technologies_used="Django, MCP")
        asset = Asset.objects.create(item_name="Lab server")
        asset.related_projects.add(project)
        safe_doc = DocumentationRecord.objects.create(
            doc_id="rb-hq-mcp",
            title="Use HQ MCP",
            sensitivity=DocumentationRecord.Sensitivity.INTERNAL,
        )
        restricted_doc = DocumentationRecord.objects.create(
            doc_id="rb-hq-mcp-token",
            title="HQ MCP token",
            sensitivity=DocumentationRecord.Sensitivity.RESTRICTED,
        )
        safe_doc.related_projects.add(project)
        restricted_doc.related_projects.add(project)

        result = services.get_resource("projects", project.slug)

        self.assertEqual(result["technologies"], ["Django", "MCP"])
        self.assertEqual(result["relationships"]["assets"], [asset.slug])
        self.assertEqual(result["relationships"]["documentation"], ["rb-hq-mcp"])

    def test_no_read_of_the_audit_log_names_a_doc_its_reader_may_not(self):
        levels = DocumentationRecord.Sensitivity
        for level in levels.values:
            doc = DocumentationRecord.objects.create(
                doc_id=f"rb-{level}", title=f"Quillwort {level}", sensitivity=level
            )
            doc.title = f"Bracken {level}"
            doc.save()
        gone = DocumentationRecord.objects.create(
            doc_id="rb-gone", title="Quillwort gone", sensitivity=levels.RESTRICTED
        )
        gone.delete()
        agent = mcp_principal()
        person = Principal("example-person", "web", operator_capabilities())

        def told(principal):
            rows = list_resource("audit", {"limit": 100}, principal=principal)["items"]
            return {
                "rows": rows,
                "each": [get_resource("audit", row["id"], principal=principal) for row in rows],
                "operations": list_resource("audit", {"events": True}, principal=principal)["items"],
                "by message": list_resource("audit", {"sort": "message"}, principal=principal)["items"],
                **{
                    f"{name} found by {text}": list_resource(name, {"query": text}, principal=principal)["items"]
                    for name in ("audit", "search")
                    for text in ("Quillwort", "Bracken", "rb")
                },
                "near a finding": [str(moment.title) for moment in near(timezone.now(), limit=50)],
            }

        withheld = (levels.SENSITIVE, levels.RESTRICTED, "gone")
        for read, answer in told(agent).items():
            for level in withheld:
                with self.subTest(read=read, level=level):
                    self.assertNotIn(f"rb-{level}", str(answer))
                    self.assertNotIn(f"Quillwort {level}", str(answer))
                    self.assertNotIn(f"Bracken {level}", str(answer))
        # The log has no gap: every row is there, and one about a safe doc is named.
        self.assertEqual([row["id"] for row in told(agent)["rows"]], [row["id"] for row in told(person)["rows"]])
        self.assertIn("rb-internal", str(told(agent)["rows"]))
        self.assertIn("rb-restricted", str(told(person)["rows"]))
        # Nothing a withheld row says decides where an order puts it.
        self.assertFalse(any(row["message"] for row in told(agent)["by message"][: len(withheld)]))

    def test_the_documentation_list_and_its_totals_leave_out_sensitive_and_restricted_records(self):
        DocumentationRecord.objects.create(
            doc_id="rb-safe",
            title="Safe",
            sensitivity=DocumentationRecord.Sensitivity.INTERNAL,
        )
        DocumentationRecord.objects.create(
            doc_id="rb-sensitive",
            title="Sensitive",
            sensitivity=DocumentationRecord.Sensitivity.SENSITIVE,
        )
        DocumentationRecord.objects.create(
            doc_id="rb-restricted",
            title="Restricted",
            sensitivity=DocumentationRecord.Sensitivity.RESTRICTED,
        )

        result = services.list_resource("documentation")

        self.assertEqual(result["total"], 1)
        self.assertEqual([record["doc_id"] for record in result["items"]], ["rb-safe"])
        self.assertEqual(sum(result["totals"]["by_status"].values()), 1)
        self.assertEqual(sum(result["totals"]["by_type"].values()), 1)

    def test_each_tool_is_served_once_and_only_execute_writes(self):
        from hq.platform.mcp.identity import set_principal
        from hq.platform.mcp.listing import widest_caller
        from hq.platform.mcp.server import mcp as served

        async def listed():
            return await served._list(None, None)

        with set_principal(widest_caller()):
            tools = {tool.name: tool for tool in async_to_sync(listed)().tools}

        self.assertEqual(set(tools), set(TOOLS))
        for name, read_only in TOOLS.items():
            with self.subTest(name):
                self.assertIs(tools[name].annotations.read_only_hint, read_only)
                self.assertTrue(callable(getattr(services, name)))
        capabilities = {item["name"]: item for item in services.describe_capabilities()["capabilities"]}
        self.assertEqual(capabilities["project.create"]["resource"], "projects")
        self.assertNotIn("certificate.upload", capabilities)

    def test_no_read_tool_answers_with_a_credential_a_controller_reported(self):
        from ..contract import served_resources

        plant_credentials()
        with host_only():
            listable = [resource.name for resource in served_resources().listable]
            answers = {
                "describe_connections": services.describe_connections(),
                "get_findings": services.get_findings(),
                "get_topology": services.get_topology(focus=f"resource:{SENTINEL_RESOURCE}", depth=5),
                "get_resource readings": services.get_resource("readings", SENTINEL_READING),
                **{f"list_resource {name}": self.readable(services.list_resource, name) for name in listable},
            }
            # A selection names every key the record has, so nothing it keeps
            # can come from anywhere but the redacted record.
            reading = answers["get_resource readings"]
            answers["get_resource readings fields"] = services.get_resource(
                "readings", SENTINEL_READING, fields=list(reading)
            )
            answers["list_resource readings fields"] = services.list_resource(
                "readings", None, fields=list(answers["list_resource readings"]["items"][0])
            )

        for name, answer in answers.items():
            with self.subTest(name):
                self.assertNoSentinel(answer)
        # The planted connection was served: the absence is not vacuous.
        self.assertIn(SENTINEL_CONNECTION, json.dumps(answers["list_resource connections"], default=str))

    def readable(self, read, *args):
        from hq.platform.application.security import AuthorizationError

        try:
            return read(*args)
        except AuthorizationError, RecordNotFound:
            return {}

    def test_derived_topology_traces_from_a_focus(self):

        declare("mcp-zone", "cloudflare.zone", {"zone": "example.com"})
        with host_only():
            topology = services.get_topology(focus="resource:mcp-zone", direction="inbound", depth=2)

        # A record of the zone is traced from the zone, which holds it.
        self.assertEqual(topology["trace"]["focus"], "zone:example.com")
        self.assertEqual(topology["trace"]["direction"], "inbound")

    def test_an_agent_can_ask_the_topology_one_standing_question(self):

        declare("mcp-lonely", "adguard.rewrite", {"domain": "app.example.test", "answer": "192.0.2.10"})
        with host_only():
            whole = services.get_topology()
            narrowed = services.get_topology(lens="unobserved-resources")
        self.assertEqual(narrowed["lens"], "unobserved-resources")
        self.assertIn("unobserved-resources", {lens["name"] for lens in whole["lenses"]})
        self.assertIn("resource:mcp-lonely", {n["id"] for n in narrowed["nodes"]})
        self.assertLess(narrowed["summary"]["nodes"], whole["summary"]["nodes"])

    def test_an_argument_a_tool_does_not_take_or_of_another_type_is_refused(self):
        async def call(name, arguments):
            return await mcp.tools[name].call(arguments)

        for name, arguments in {
            "get_resource": {"name": "projects", "identifier": "x", "feilds": ["slug"]},
            "list_resource": {"name": "projects", "fields": "slug"},
            "get_findings": {"limit": "1"},
        }.items():
            with self.subTest(name), self.assertRaises(ValueError):
                async_to_sync(call)(name, arguments)

    def test_an_agent_reads_only_the_keys_it_names(self):
        project = Project.objects.create(name="Named keys")

        async def call(name, arguments):
            return await mcp.tools[name].call(arguments)

        detail = async_to_sync(call)(
            "get_resource", {"name": "projects", "identifier": project.slug, "fields": ["slug"]}
        )
        with host_only():
            found = async_to_sync(call)("get_findings", {"severity": "serious", "limit": 1})

        self.assertEqual(detail, {"slug": project.slug})
        self.assertLessEqual(len(found["findings"]), 1)
        self.assertIn("truncated", found["summary"])

    def test_connection_state_is_filtered_by_the_agents_grant(self):
        from hq.platform.application.connections.reachable import ConnectionInstance, ConnectionSpec
        from hq.platform.application.security import agent_principal

        from ..identity import set_principal

        instance = ConnectionInstance(
            "example-infra", "Example infrastructure", "example", "good", "healthy", credential_model="none"
        )
        spec = ConnectionSpec(
            "example.infrastructure",
            "Infrastructure authority",
            "Requires infrastructure management.",
            Capability.MANAGE_INFRASTRUCTURE,
            lambda: (instance,),
        )
        reader = agent_principal("example-agent", "mcp", frozenset({"read"}))
        with offering(spec, alone=True), set_principal(reader):
            listed = services.list_resource("connections")

        self.assertNotIn("example.infrastructure", [item["family"] for item in listed["items"]])
        self.assertNotIn(instance.id, [item["id"] for item in listed["items"]])


_NO_VERIFIER = sentinel("_NO_VERIFIER")
RESOURCE = "https://hq.example.test/api"


def _accept_the_example_token(bearer):
    """The identity provider, reduced to the one token these tests present."""

    if bearer != TOKEN:
        raise ValueError("not a token this provider issued")
    return Principal("example-agent", "mcp", frozenset({Capability.READ}))


def admitting(verifier, seen=None):
    """HQ's admission, reduced to ``verifier``: a principal, or why there is none.

    Each bearer and the source it came from are kept in ``seen``.
    """

    from hq.platform.application.agent_admission import MISSING, Unadmitted

    async def admit(bearer, source):
        if seen is not None:
            seen.append((bearer, source))
        if not bearer:
            return MISSING
        try:
            return verifier(bearer)
        except AuthorizationError as exc:
            return Unadmitted(exc.code, exc.reason, verified=True)
        except ValueError:
            return Unadmitted(Code.INVALID_TOKEN, "The access token was not accepted.", verified=False)

    return admit


class BoundaryRequests(TestCase):
    """One request through the boundary, for the door's test classes; it has no tests of its own."""

    @staticmethod
    async def _allowed_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 204,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    def _request(
        self,
        *,
        client: str = "100.64.0.10",
        host: str = "a-docker-host",
        token: str | None = TOKEN,
        origin: str | None = None,
        forwarded_for: str | None = None,
        allowed_hosts: tuple[str, ...] = ("a-docker-host",),
        allowed_origins: tuple[str, ...] = (),
        verifier=_accept_the_example_token,
        app=None,
        seen=None,
        headers_seen=None,
        extra_headers=(),
        admit=None,
    ) -> tuple[int, dict]:
        headers = [(b"host", host.encode()), *extra_headers]
        if token is not None:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        if origin:
            headers.append((b"origin", origin.encode()))
        if forwarded_for:
            headers.append((b"x-forwarded-for", forwarded_for.encode()))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": headers,
            "client": (client, 12345),
            "server": ("100.64.0.20", 8000),
        }
        sent: list[dict] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        boundary = MCPBoundary(
            app or self._allowed_app,
            gate=TailnetGate(
                allowed_hosts=allowed_hosts,
                allowed_networks=("100.64.0.0/10", "fd7a:115c:a1e0::/48"),
                allowed_origins=allowed_origins,
            ),
            resource=RESOURCE,
            admit=admit or (None if verifier is _NO_VERIFIER else admitting(verifier, seen)),
        )
        async_to_sync(boundary)(scope, receive, send)
        start = next(message for message in sent if "status" in message)
        if headers_seen is not None:
            headers_seen.update((name.decode(), value.decode()) for name, value in start.get("headers", []))
        status = start["status"]
        body = b"".join(message.get("body", b"") for message in sent)
        return status, json.loads(body) if body else {}


class MCPBoundaryTests(BoundaryRequests):
    @override_settings(ALLOWED_HOSTS=["hq.example.test"])
    def test_every_resource_reads_for_a_caller_on_a_host_only_the_boundary_serves(self):
        """The boundary's hosts are not the web's, and no read holds a caller
        the boundary let in to the web's."""

        from asgiref.sync import sync_to_async

        from hq.platform.application.security import AuthorizationError

        from ..contract import served_resources

        listable, failed = [], {}

        def read_every_resource():
            listable.extend(resource.name for resource in served_resources().listable)
            for name in listable:
                try:
                    services.list_resource(name)
                except AuthorizationError, RecordNotFound:
                    continue
                except Exception as exc:  # noqa: BLE001 - every resource that fails is named, not only the first
                    failed[name] = repr(exc)

        async def app(scope, receive, send):
            await sync_to_async(read_every_resource)()
            await self._allowed_app(scope, receive, send)

        everything = Principal("example-agent", "mcp", frozenset(Capability))
        with host_only():
            status, _ = self._request(
                host="192.0.2.7:8000",
                allowed_hosts=("192.0.2.7",),
                verifier=lambda bearer: everything,
                app=app,
            )

        self.assertEqual(status, 204)
        self.assertIn("hq", listable)
        self.assertEqual(failed, {})

    def test_allows_direct_authenticated_tailnet_peer(self):
        status, body = self._request()

        self.assertEqual(status, 204)
        self.assertEqual(body, {})

    def test_denies_lan_peer_even_with_valid_token(self):
        status, body = self._request(client="192.0.2.10")

        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")

    def test_does_not_trust_spoofed_forwarded_address(self):
        status, _ = self._request(client="192.0.2.10", forwarded_for="100.64.0.10")

        self.assertEqual(status, 404)

    def test_rejects_invalid_host(self):
        status, body = self._request(host="hq.example.com")

        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_host")

    def test_allows_bracketed_tailnet_ipv6_host(self):
        status, _ = self._request(
            client="fd7a:115c:a1e0::10",
            host="[fd7a:115c:a1e0::20]:8000",
            allowed_hosts=("fd7a:115c:a1e0::20",),
        )

        self.assertEqual(status, 204)

    def test_rejects_browser_origin_by_default(self):
        status, body = self._request(origin="https://evil.example")

        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "invalid_origin")

    def test_rejects_missing_or_invalid_token(self):
        for token in (None, "wrong"):
            with self.subTest(token=token):
                status, body = self._request(token=token)
                self.assertEqual(status, 401)
                self.assertEqual(body["error"], "invalid_token")

    def test_disables_endpoint_without_a_verifier_or_allowed_hosts(self):
        """No way to authenticate is off, not open to a weaker way in."""

        for verifier, hosts in (
            (_NO_VERIFIER, ("a-docker-host",)),
            (_accept_the_example_token, ()),
        ):
            with self.subTest(verifier=verifier, hosts=hosts):
                status, body = self._request(verifier=verifier, allowed_hosts=hosts)
                self.assertEqual(status, 404)
                self.assertEqual(body["error"], "not_found")


class AgentIdentityTests(BoundaryRequests):
    """A Pocket ID token names the agent that presented it.

    A static bearer names nobody, so every call it made would land in the
    audit log as one constant actor. These pin the difference, and pin the property
    the approval gate depends on.
    """

    A_JWT = "header.payload.signature"

    def _capturing_app(self):
        """An inner app that records who the boundary said was calling."""

        seen: dict = {}

        async def app(scope, receive, send):
            from ..identity import current_principal

            seen["principal"] = current_principal()
            await self._allowed_app(scope, receive, send)

        return app, seen

    @staticmethod
    def _verifier_returning(principal):
        return lambda bearer: principal

    def test_a_verified_token_becomes_the_agent_that_presented_it(self):
        agent = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        app, seen = self._capturing_app()

        status, _ = self._request(token=self.A_JWT, verifier=self._verifier_returning(agent), app=app)

        self.assertEqual(status, 204)
        self.assertEqual(seen["principal"].actor, "example-agent")

    def test_an_agent_is_never_treated_as_a_person(self):
        """The one line the approval gate hangs on.

        `application.approvals` waives the hold for an interactive principal.
        If an agent's interface ever joined `INTERACTIVE_INTERFACES`, every
        infrastructure change it made would self-approve, silently and without
        anything failing.
        """

        agent = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        app, seen = self._capturing_app()

        self._request(token=self.A_JWT, verifier=self._verifier_returning(agent), app=app)

        self.assertFalse(is_interactive(seen["principal"]))

    def test_capabilities_are_the_token_grant_and_are_never_widened(self):
        granted = frozenset({Capability.READ, "write_projects"})
        agent = Principal("example-agent", "mcp", granted)
        app, seen = self._capturing_app()

        self._request(token=self.A_JWT, verifier=self._verifier_returning(agent), app=app)

        self.assertEqual(seen["principal"].capabilities, granted)
        self.assertFalse(seen["principal"].permits("delete_projects"))

    def test_a_static_bearer_is_refused(self):
        """There is no static bearer: presenting one is an unauthenticated
        request like any other."""

        def only_jwts(bearer):
            raise ValueError("not a token this provider issued")

        status, body = self._request(token="s" * 48, verifier=only_jwts)

        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "invalid_token")

    def test_a_rejected_token_ends_the_request(self):
        """A failed verification is a refusal; there is nothing to fall back to."""

        def refuse(bearer):
            raise ValueError("not accepted")

        status, body = self._request(token=self.A_JWT, verifier=refuse)

        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "invalid_token")

    def test_a_verifier_alone_is_enough_to_serve(self):
        """A deployment can retire the shared secret entirely."""

        agent = Principal("example-agent", "mcp", frozenset({Capability.READ}))

        status, _ = self._request(
            token=self.A_JWT,
            verifier=self._verifier_returning(agent),
        )

        self.assertEqual(status, 204)

    def test_the_caller_does_not_outlive_the_request(self):
        from ..identity import current_principal

        agent = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        self._request(token=self.A_JWT, verifier=self._verifier_returning(agent))

        from hq.platform.application.security import AuthorizationError

        # Nothing is left bound, and nothing is filled in for it.
        with self.assertRaises(AuthorizationError):
            current_principal()


class TheCallerReachesTheToolTests(TestCase):
    """End to end: the identity the door verified is the one a tool acts as.

    The boundary binds the caller in a context variable, and the MCP server runs
    each stateless request on a task started from a task group that belongs to
    the application's lifespan, then hops to a worker thread for the tool: two
    places a context can be lost. There is no fallback identity, so a lost caller
    would refuse every tool call.
    """

    def test_a_tool_call_runs_as_the_agent_that_presented_the_token(self):
        import httpx2
        from starlette.applications import Starlette
        from starlette.routing import Mount

        agent = Principal("example-agent", "mcp", frozenset({Capability.READ}))
        seen = {}

        def capture(*, principal, name):
            seen["actor"] = principal.actor
            return {"connections": []}

        # An application and session manager of this run's own: a manager is
        # started once, and the one the ASGI module mounts is left alone.
        served = mcp.served()
        application = Starlette(
            routes=[
                Mount(
                    "/mcp",
                    app=MCPBoundary(
                        served.application,
                        gate=TailnetGate(allowed_hosts=("testserver",), allowed_networks=("100.64.0.0/10",)),
                        admit=admitting(lambda bearer: agent),
                    ),
                )
            ],
        )

        # Driven over httpx2's own ASGI transport, as the static-asset tests are,
        # rather than Starlette's TestClient: that one wants a second HTTP
        # client installed, and a test is no reason to ship one. The session
        # manager is entered first and by hand, which is all an app lifespan
        # does, so its task group still exists before any caller is bound,
        # the order that makes a lost context observable.
        async def call():
            transport = httpx2.ASGITransport(app=application, client=("100.64.0.10", 50000))
            async with (
                served.sessions.run(),
                httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client,
            ):
                return await client.post(
                    "/mcp/",
                    headers={
                        "Authorization": "Bearer header.payload.signature",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "describe_connections", "arguments": {}},
                    },
                )

        with mock.patch("hq.platform.mcp.services.describe_application_connections", side_effect=capture):
            response = async_to_sync(call)()

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('"isError":true', response.text.replace(" ", ""))
        self.assertEqual(seen.get("actor"), "example-agent")
