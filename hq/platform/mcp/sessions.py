"""MCP sessions, each bound to the tool list its client was told.

A client of the 2025 transport keeps the tool list it read at ``initialize``
and holds every answer to it, and HQ serves that transport stateless with
JSON answers, so no ``notifications/tools/list_changed`` can reach it. Its
session id is the one signal it heeds: the spec answers a request naming a
session the server does not know with 404, and the client then initializes
again and lists afresh. So each id carries a digest of the list as served,
and a release, a composition or a reload that changes any tool makes every
id minted before it unknown.

Security: an id grants nothing. Every request is admitted by its own bearer at
the door, and the SDK serves each one alone, so an id only says which list
its client holds.
"""

import json
from collections.abc import Callable
from uuid import uuid4

from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send
lazy from mcp import types

from .security import rpc_error, whole_body

_HEADER = MCP_SESSION_ID_HEADER.encode()


class Sessions:
    """The SDK's stateless application behind session ids bound to ``told()``, the list served now."""

    def __init__(self, app: ASGIApp, told: Callable[[], str]) -> None:
        self.app = app
        self.told = told

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        served = self.told()
        presented = Headers(scope=scope).get(MCP_SESSION_ID_HEADER)
        if presented is not None:
            if presented.rpartition(".")[2] != served:
                # The spec's answer for a session the server does not know.
                await rpc_error(
                    scope, receive, send, status=404, code=types.INVALID_REQUEST, message="Session not found"
                )
                return
            await self.app(scope, receive, send)
            return
        body, replay = await whole_body(receive)
        if not _initializes(body):
            await self.app(scope, replay, send)
            return
        session = f"{uuid4().hex}.{served}".encode()

        async def minting(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 200:
                message = {**message, "headers": [*message.get("headers", ()), (_HEADER, session)]}
            await send(message)

        await self.app(scope, replay, minting)


def _initializes(body: bytes) -> bool:
    try:
        message = json.loads(body) if body else None
    except ValueError:
        return False
    return isinstance(message, dict) and message.get("method") == "initialize"
