"""Call the bridge application from a test, as a request on its Unix socket.

The application runs under ``async_to_sync``, so an action's database work
happens on the test's own thread and sees the test's transaction. That
connection is the test's to close, so the application's connection hygiene is
set aside here, as Django's test client sets aside the request signals'. The
scope names a Unix listener, which is the only kind the application serves.
"""

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from asgiref.sync import async_to_sync

# jsonschema ships without inline type information.
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from hq.domains.control_plane.bridge_application import application
from hq.domains.control_plane.bridge_contract import CONTRACT_URI, contract

UNIX_LISTENER = ("/run/example/bridge.sock", None)


@dataclass(frozen=True)
class Answer:
    status: int
    media_type: str
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


def request(
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: bytes = b"",
    method: str = "POST",
    server: tuple[str, int | None] | None = UNIX_LISTENER,
    app: Any = application,
    headers: tuple[tuple[bytes, bytes], ...] = (),
) -> Answer:
    """One raw request to the bridge application."""

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": urlencode(query or {}, doseq=True).encode(),
        "headers": [(b"host", b"bridge"), *headers],
        "client": None,
        "server": server,
    }
    sent = [{"type": "http.request", "body": body, "more_body": False}]
    received: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return sent.pop(0) if sent else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        received.append(message)

    async_to_sync(app)(scope, receive, send)
    start = next(message for message in received if message["type"] == "http.response.start")
    media_type = dict(start["headers"]).get(b"content-type", b"").decode()
    content = b"".join(m.get("body", b"") for m in received if m["type"] == "http.response.body")
    return Answer(start["status"], media_type, content)


def worker() -> Any:
    """The automation worker's socket, for a test that calls as the worker does."""

    from hq.domains.control_plane.bridge_application import worker_application

    return worker_application


def events() -> Any:
    """The event readers' socket, for a test that calls as the listener does."""

    from hq.domains.control_plane.bridge_application import events_application

    return events_application


def call(action: str, payload: Any = None, *, app: Any = application, **query: Any) -> Any:
    """Run one action and return its answer, failing on a refusal or an answer
    off the contract the Go controller's client is generated from.

    Keyword names are the contract's with underscores for hyphens.
    """

    answer = request(
        f"/{action}",
        query={name.replace("_", "-"): value for name, value in query.items()},
        body=json.dumps(payload).encode() if payload is not None else b"",
        app=app,
    )
    if answer.status != 200:
        raise AssertionError(f"bridge {action} answered {answer.status}: {answer.body.decode()}")
    answered = answer.json()
    escaped = f"/{action}".replace("/", "~1")
    pointer = f"{CONTRACT_URI}#/paths/{escaped}/post/responses/200/content/application~1json/schema"
    registry: Registry = Registry().with_resource(
        CONTRACT_URI, Resource.from_contents(contract(), default_specification=DRAFT202012)
    )
    problem = best_match(Draft202012Validator({"$ref": pointer}, registry=registry).iter_errors(answered))
    if problem is not None:
        raise AssertionError(f"bridge {action} answered off its contract: {problem.message}")
    return answered
