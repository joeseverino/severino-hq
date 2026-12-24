"""Watch one HQ resource from a shell: a line on stdout each time HQ stores
a change to it, pushed over MCP's listen stream and never polled.

The CLI adapter beside MCP and the API: an MCP client of HQ's own endpoint,
holding one ``subscriptions/listen`` stream on the resource
(``hq/platform/mcp/listen.py``), and reading it again through ``resources/read``
each time it is told it changed. Each line says the address and what moved,
field by field, so Claude Code's Monitor wakes on it with the answer in
hand. Run it as ``mise run watch <address>``.

Security:

- It signs in as a person's own device: the identity provider client
  ``HQ_WATCH_CLIENT``, which an administrator grants the ``own_device``
  permission. HQ offers no dynamic registration, and a client known only by
  its metadata document is never a device, so the client is made once, by
  hand.
- It signs in through the MCP SDK's own OAuth client: authorization code with
  PKCE, through a loopback redirect on ``CALLBACK_PORT`` (RFC 8252), with no
  client secret. The refresh token is kept in a file only its owner may read
  or write, under ``~/.local/state/hq-watch``.
- HQ reads the resource as the device's person on every change, so it sees
  only what that person's grant reads; a resource it may not read refuses
  the watch before anything is streamed. Every read is HQ's own door's,
  recorded and attributed to the device, which the Agents page blocks on
  its own.
"""

import argparse
import asyncio
import contextlib
import json
import os
import sys
import webbrowser
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
from mcp import Client
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import streamable_http_client
from mcp.client.subscriptions import SubscriptionLost
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from mcp.shared.exceptions import ConnectionClosedError, MCPError
from mcp.shared.subscriptions import ResourceUpdated
from mcp.shared.uri_template import UriTemplate
from pydantic import AnyUrl

# The loopback port the client's redirect URI names, as it is registered.
CALLBACK_PORT = 8977
REDIRECT = f"http://localhost:{CALLBACK_PORT}/callback"
# The protocol revision listen streams ride on.
PROTOCOL = "2026-07-28"
# The longest line printed: a Monitor event is one line, read whole.
LINE = 2000
# How long to wait before listening again after a stream dropped, in seconds.
AGAIN = 5.0
# The client as its identity provider registers it: public, so it holds no secret.
CLIENT = OAuthClientMetadata(
    redirect_uris=[AnyUrl(REDIRECT)],
    grant_types=["authorization_code", "refresh_token"],
    response_types=["code"],
    token_endpoint_auth_method="none",  # noqa: S106 - the method's name, a client with no secret
    client_name="hq watch",
)


def address(resource: str, identifier: str | None = None) -> str:
    """The ``hq://`` address a resource is watched at: as given, a fixed
    view by its name, or one record of a kind by its identifier, expanded
    as HQ's own templates expand it."""

    if resource.startswith("hq://"):
        return resource
    if identifier is None:
        return UriTemplate.parse("hq://{view}").expand({"view": resource})
    return UriTemplate.parse(f"hq://{resource}/{{identifier}}").expand({"identifier": identifier})


def moved(was: Any, now: Any, at: str = "") -> dict[str, Any]:
    """Each value that differs between two answers, by its dotted path; a
    value gone is None."""

    if isinstance(was, Mapping) and isinstance(now, Mapping):
        found: dict[str, Any] = {}
        for key in dict.fromkeys([*was, *now]):
            found |= moved(was.get(key), now.get(key), f"{at}.{key}" if at else str(key))
        return found
    return {} if was == now else {at or ".": now}


def said(uri: str, changed: Mapping[str, Any]) -> str:
    """One line for one change: when, the address, and each value that moved."""

    values = "; ".join(f"{path}={json.dumps(value, separators=(',', ':'))}" for path, value in changed.items())
    whole = f"{datetime.now(UTC).isoformat(timespec='seconds')} {uri} {values}"
    return whole if len(whole) <= LINE else f"{whole[: LINE - 1]}…"


class Kept(TokenStorage):
    """The device's tokens in a file only its owner reads, and its client as registered."""

    def __init__(self, client_id: str, directory: Path) -> None:
        self._client = OAuthClientInformationFull(client_id=client_id, **CLIENT.model_dump())
        self._file = directory / f"{client_id}.json"

    async def get_tokens(self) -> OAuthToken | None:
        with contextlib.suppress(FileNotFoundError, ValueError):
            return OAuthToken.model_validate_json(self._file.read_text(encoding="utf-8"))
        return None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        written = self._file.with_suffix(".new")
        descriptor = os.open(written, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as kept:
            kept.write(tokens.model_dump_json())
        written.replace(self._file)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        """Keep the client as registered by hand: nothing the flow learns replaces it."""


async def _signed_in(authorization: str) -> None:
    print(f"Sign in to HQ as this device: {authorization}", file=sys.stderr)
    webbrowser.open(authorization)


async def _redirected() -> AuthorizationCodeResult:
    """The code the identity provider's redirect brings to the loopback port."""

    arrived: asyncio.Future[dict[str, list[str]]] = asyncio.get_running_loop().create_future()

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = (await reader.readline()).decode("latin-1").split()
        query = parse_qs(urlsplit(request[1]).query) if len(request) > 1 else {}
        if "code" in query and not arrived.done():
            arrived.set_result(query)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nSigned in to HQ.\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", CALLBACK_PORT)
    async with server:
        query = await arrived
    return AuthorizationCodeResult(
        code=query["code"][0],
        state=next(iter(query.get("state", ())), None),
        iss=next(iter(query.get("iss", ())), None),
    )


async def _read(client: Client, uri: str) -> Any:
    found = await client.read_resource(uri)
    text = getattr(found.contents[0], "text", "") if found.contents else ""
    return json.loads(text) if text else None


async def watch(hq: str, client_id: str, uri: str, *, directory: Path) -> int:
    """Print a line each time ``uri`` changes, while HQ is away too, until HQ
    refuses it: then the exit status, its reason said."""

    endpoint = f"{hq.rstrip('/')}/api/mcp/"
    auth = OAuthClientProvider(
        server_url=endpoint,
        client_metadata=CLIENT,
        storage=Kept(client_id, directory),
        redirect_handler=_signed_in,
        callback_handler=_redirected,
    )
    # A listen stream is quiet between changes, so reading it waits without end,
    # and one HQ is not there to answer fails alone, leaving the client to listen again.
    async with (
        httpx2.AsyncClient(auth=auth, timeout=httpx2.Timeout(30.0, read=None)) as http,
        Client(
            streamable_http_client(endpoint, http_client=http, keep_open_on_network_error=True), mode=PROTOCOL
        ) as client,
    ):
        try:
            last = await _read(client, uri)
            print(f"Watching {uri}.", file=sys.stderr)
            while True:
                try:
                    async with client.listen(resource_subscriptions=[uri]) as stream:
                        # A change stored before the stream opened is read once it has.
                        last = await _told(client, uri, last)
                        async for event in stream:
                            if isinstance(event, ResourceUpdated) and event.uri == uri:
                                last = await _told(client, uri, last)
                except SubscriptionLost, ConnectionClosedError:
                    await asyncio.sleep(AGAIN)
        # Caught inside the client, whose exit wraps what crosses it in an exception group.
        except MCPError as refused:
            print(f"The watch ended: {refused}", file=sys.stderr)
            return 1


async def _told(client: Client, uri: str, last: Any) -> Any:
    now = await _read(client, uri)
    if changed := moved(last, now):
        print(said(uri, changed), flush=True)
    return now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="watch", description=__doc__.split("\n\n")[0])
    parser.add_argument("resource", help="An hq:// address, a fixed view's name, or a kind with an identifier")
    parser.add_argument("identifier", nargs="?", help="The record's identifier, with a kind")
    asked = parser.parse_args(argv)
    hq, client_id = os.environ.get("HQ_WATCH_URL", ""), os.environ.get("HQ_WATCH_CLIENT", "")
    if not (hq and client_id):
        print("Set HQ_WATCH_URL to HQ's address and HQ_WATCH_CLIENT to this device's client id.", file=sys.stderr)
        return 2
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "hq-watch"
    try:
        return asyncio.run(watch(hq, client_id, address(asked.resource, asked.identifier), directory=state))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
