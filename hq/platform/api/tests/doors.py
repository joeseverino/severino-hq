"""Every door a caller reaches HQ through, each driven by its own client, so a
promise HQ makes at all of them is one test run at each.

A call is named in the MCP tool vocabulary, which ``hq_call`` already speaks
(``execute_capability``, ``get_resource`` and the rest, with their
arguments), and each door turns it into its own request: the machine API an
HTTP request with a bearer token, MCP the SDK's client over the served door,
the operator's shell ``hq_call``'s answer, an extension the SDK's
``execute_capability``. Each answers as an MCP caller reads it: a success's
fields beside ``ok``, a refusal ``{"ok": false, "error": ...}``.

A test calls ``at_the_door(self)`` in its ``setUp``, loops ``for door in
each_door(self, caller)``, and runs its promise inside ``with door:``.
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from threading import local
from typing import Any, override
from unittest import TestCase, mock
from urllib.parse import urlencode

import httpx2
from asgiref.sync import async_to_sync
from django.db import transaction
from django.test import Client, override_settings
from mcp import Client as MCPClient
from mcp.client.streamable_http import streamable_http_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.routing import Mount

from hq.config.asgi import MCP_DOOR, admit_agent
from hq.platform.application import automation_adoption, tokens
from hq.platform.application.security import MCP_INTERFACE, MCP_OPERATION, Principal, cli_principal
from hq.platform.core.doorway import BoundDoor
from hq.platform.core.management.commands.hq_call import answered
from hq.platform.mcp.security import MCPBoundary, TailnetGate
from hq.platform.mcp.server import ToolServer, mcp
from hq_sdk.capabilities import execute_capability as sdk_execute

from ..testing import ContractClient
from .tokens import ISSUER, RESOURCE, _serving, _token

# The identity provider the API's tokens are verified against.
AT_THE_DOOR = {
    "OIDC_ISSUER": ISSUER,
    "SEVERINO_API_RESOURCE": RESOURCE,
    "SEVERINO_API_LEEWAY_SECONDS": 30,
    "OIDC_RP_SIGN_ALGO": "RS256",
}
CAPABILITY = "execute_capability"
# The tailnet address an agent calls from, unless its caller names another.
AGENT_ADDRESS = "100.64.0.10"


@dataclass(frozen=True)
class Caller:
    """An agent as its token names it: its client, the grant its scope carries,
    any claim of its own (a person's ``sub`` and groups), and the address its
    calls over HTTP come from."""

    client: str
    scope: str
    claims: Mapping[str, Any] = field(default_factory=dict)
    address: str = AGENT_ADDRESS

    def principal(self) -> Principal:
        claims = {"client_id": self.client, "sub": f"client-{self.client}", "scope": self.scope, **self.claims}
        return tokens.token_principal(claims, MCP_INTERFACE)

    def bearer(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {_token(self.client, **{'scope': self.scope, **self.claims})}"}


# The person at the host's shell, who holds no token: only the shell and an extension act as them.
OPERATOR = None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _query(arguments: Mapping[str, Any]) -> str:
    """Arguments as a query string carries them: text as it is, a list
    comma-separated, an object member by member (``where[branch]``), and any
    other value as its JSON."""

    text: dict[str, str] = {}
    for name, value in arguments.items():
        if isinstance(value, Mapping):
            text |= {f"{name}[{member}]": _text(held) for member, held in value.items()}
        elif isinstance(value, list):
            text[name] = ",".join(map(_text, value))
        else:
            text[name] = _text(value)
    return f"?{urlencode(text)}" if text else ""


class Door:
    name = ""

    def carries(self, caller: Caller | None, tool: str) -> bool:
        raise NotImplementedError

    def call(self, caller: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        raise NotImplementedError


class Api(Door):
    """The machine API, each response held to its OpenAPI document.

    ``documented=False`` sends changes and the capability catalog through a
    plain client, for a test whose capabilities (a supplied playbook's) the
    committed document does not list.
    """

    name = "api"

    def __init__(self, *, documented: bool = True) -> None:
        self.documented = documented
        # A client of each thread's own, for calls made at once.
        self._clients = local()

    def _client(self, tool: str) -> Client:
        plain = not self.documented and tool in {CAPABILITY, "describe_capabilities"}
        kind = "plain" if plain else "contract"
        if not hasattr(self._clients, kind):
            setattr(self._clients, kind, Client() if plain else ContractClient())
        client: Client = getattr(self._clients, kind)
        return client

    @override
    def carries(self, caller: Caller | None, tool: str) -> bool:
        return caller is not OPERATOR

    @override
    def call(self, caller: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        rest = dict(arguments)
        client = self._client(tool)
        headers = caller.bearer()
        if tool == CAPABILITY:
            payload = dict(rest.pop("payload", {}))
            # The API's own place for a retry key is its header.
            if "idempotency_key" in payload:
                headers["Idempotency-Key"] = payload.pop("idempotency_key")
            response = client.post(
                f"/api/v2/capabilities/{rest.pop('name')}/",
                data=json.dumps({"payload": payload, **rest}),
                content_type="application/json",
                headers=headers,
                REMOTE_ADDR=caller.address,
            )
        else:
            response = client.get(_path(tool, rest), headers=headers, REMOTE_ADDR=caller.address)
        body = response.json()
        if body.get("ok") and isinstance(body.get("data"), dict):
            return {"ok": True, **body["data"]}
        return body


def _path(tool: str, arguments: dict[str, Any]) -> str:
    """The API path a read tool's call is, with what is left of its arguments as the query."""

    if tool == "get_resource":
        return f"/api/v2/resources/{arguments.pop('name')}/{arguments.pop('identifier')}/{_query(arguments)}"
    if tool == "list_resource":
        # The API takes a list's filters as parameters beside its paging.
        name, filters = arguments.pop("name"), arguments.pop("filters", None) or {}
        return f"/api/v2/resources/{name}/{_query({**filters, **arguments})}"
    paths = {
        "describe_resources": "resources",
        "describe_capabilities": "capabilities",
        "describe_connections": "connections",
        "get_topology": "topology",
        "get_findings": "findings",
    }
    return f"/api/v2/{paths[tool]}/{_query(arguments)}"


# Where the MCP door is served: a host only its boundary allows, since no read
# may hold its caller to the web's.
MCP_HOST = "mcp.example.test"
MCP_URL = f"http://{MCP_HOST}{MCP_DOOR}/"


def mcp_application(server: ToolServer = mcp) -> tuple[StreamableHTTPSessionManager, Starlette]:
    """``server`` behind the door production serves it at (the network gates,
    HQ's own admission of each bearer, the SDK's transport), and the sessions it
    runs on, which whoever serves it runs."""

    served = server.served()
    # The networks production trusts: the tailnet, and loopback for the proxy and the health probe.
    gate = TailnetGate(allowed_hosts=(MCP_HOST,), allowed_networks=("100.64.0.0/10", "127.0.0.0/8"))
    boundary = MCPBoundary(served.application, gate=gate, resource=RESOURCE, admit=admit_agent)
    door = BoundDoor(boundary, interface=MCP_INTERFACE, operation=MCP_OPERATION)
    return served.sessions, Starlette(routes=[Mount(MCP_DOOR, app=door)])


@asynccontextmanager
async def mcp_served(server: ToolServer = mcp, address: str = AGENT_ADDRESS) -> AsyncIterator[httpx2.AsyncClient]:
    """An HTTP client of ``server`` at the MCP door, calling from ``address``."""

    sessions, application = mcp_application(server)
    transport = httpx2.ASGITransport(app=application, client=(address, 50000))
    async with sessions.run(), httpx2.AsyncClient(transport=transport) as client:
        yield client


type Post = Callable[..., Awaitable[httpx2.Response]]


async def posting[T](steps: Callable[[Post], Awaitable[T]], server: ToolServer = mcp) -> T:
    """What ``steps(post)`` answers, ``post(caller, body, **headers)`` sending
    ``body`` to the served MCP door as it stands: text, bytes, or pieces of
    them streamed one ASGI message each."""

    async with mcp_served(server) as client:

        async def post(caller: Caller, body: Any, **headers: str) -> httpx2.Response:
            accepts = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            sent = {name.replace("_", "-"): value for name, value in headers.items()}
            return await client.post(MCP_URL, headers=accepts | caller.bearer() | sent, content=body)

        return await steps(post)


def rpc(method: str, ident: int = 1, **params: Any) -> str:
    """One JSON-RPC request, as an MCP client writes it."""

    return json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})


class Mcp(Door):
    """MCP over HTTP, through the SDK's own client, which holds each answer to
    the output schema its tool lists. It declares no extension."""

    name = "mcp"

    @override
    def carries(self, caller: Caller | None, tool: str) -> bool:
        return caller is not OPERATOR

    @override
    def call(self, caller: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        async def run() -> Any:
            async with mcp_served(address=caller.address) as http:
                http.headers.update(caller.bearer())
                async with MCPClient(streamable_http_client(MCP_URL, http_client=http)) as client:
                    return await client.call_tool(tool, dict(arguments))

        return async_to_sync(run)().structured_content


class Shell(Door):
    """``hq_call``, as the operator runs it on the host."""

    name = "hq_call"

    @override
    def carries(self, caller: Caller | None, tool: str) -> bool:
        return caller is OPERATOR

    @override
    def call(self, caller: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        return answered(json.dumps({"tool": tool, "arguments": dict(arguments)}))


class Sdk(Door):
    """An extension running a capability as the caller it acts for."""

    name = "hq_sdk"

    @override
    def carries(self, caller: Caller | None, tool: str) -> bool:
        return tool == CAPABILITY

    @override
    def call(self, caller: Any, tool: str, arguments: Mapping[str, Any]) -> Any:
        rest = dict(arguments)
        principal = cli_principal() if caller is OPERATOR else caller.principal()
        return sdk_execute(rest.pop("name"), rest.pop("payload", {}), principal=principal, **rest)


API, MCP, SHELL, SDK = Api(), Mcp(), Shell(), Sdk()
DOORS: tuple[Door, ...] = (API, MCP, SHELL, SDK)


class At:
    """One door as one caller asks through it. Entered, it is a subtest named
    for the door, in a process that has read no adopted catalog yet, as a
    shell's has not, and what the door wrote is rolled back on leaving."""

    def __init__(self, case: TestCase, door: Door, caller: Caller | None) -> None:
        self.case, self.door, self.caller = case, door, caller
        self._entered: AbstractContextManager[At] | None = None

    @property
    def name(self) -> str:
        return self.door.name

    def __call__(self, tool: str, **arguments: Any) -> Any:
        return self.door.call(self.caller, tool, arguments)

    def capability(self, name: str, payload: Mapping[str, Any], **carried: Any) -> Any:
        return self(CAPABILITY, name=name, payload=dict(payload), **carried)

    def as_(self, caller: Caller) -> At:
        """The same door, asked through by another caller."""

        return At(self.case, self.door, caller)

    @contextmanager
    def _within(self) -> Iterator[At]:
        fresh = mock.patch.object(automation_adoption._THIS_PROCESS, "known", None)
        with self.case.subTest(door=self.name), fresh, transaction.atomic():
            yield self
            transaction.set_rollback(True)

    def __enter__(self) -> At:
        self._entered = self._within()
        return self._entered.__enter__()

    def __exit__(self, *raised: Any) -> bool | None:
        assert self._entered is not None
        return self._entered.__exit__(*raised)


def at_the_door(case: TestCase) -> None:
    """The identity provider the API's tokens are verified against, for the rest of ``case``."""

    case.enterContext(override_settings(**AT_THE_DOOR))
    case.enterContext(_serving())


def each_door(case: TestCase, caller: Caller | None, *tools: str, doors: tuple[Door, ...] = DOORS) -> Iterator[At]:
    """Each of ``doors`` that carries ``caller`` and every one of ``tools`` (a capability's call by default)."""

    for door in doors:
        if all(door.carries(caller, tool) for tool in tools or (CAPABILITY,)):
            yield At(case, door, caller)
