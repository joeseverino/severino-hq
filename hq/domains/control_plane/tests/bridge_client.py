"""Call the bridge application from a test, as a request on its Unix socket.

The application runs under ``async_to_sync``, so an action's database work
happens on the test's own thread and sees the test's transaction. That
connection is the test's to close, so the application's connection hygiene is
set aside here, as Django's test client sets aside the request signals'. The
scope names a Unix listener, which is the only kind the application serves.
"""

import json
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlencode

from asgiref.sync import async_to_sync
from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from hq.domains.control_plane.bridge_actions import ACTIONS, DECLARED, EVENTS_ACTIONS
from hq.domains.control_plane.bridge_application import application, bridge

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
    try:
        TypeAdapter(DECLARED[action].answer).validate_json(answer.body, strict=True)
    except ValidationError as exc:
        raise AssertionError(f"bridge {action} answered off its contract: {exc}") from exc
    return answer.json()


def recording(ran: list[tuple[str, Any]]) -> Any:
    """The bridge with each action replaced by a note of its name and the payload it was given, as JSON."""

    def noted(name: str):
        return lambda parameters, payload: ran.append((name, to_jsonable_python(payload))) or {"ok": True}

    return bridge(tuple(replace(action, run=noted(action.name)) for action in (*ACTIONS, *EVENTS_ACTIONS)))


def send(action: str, payload: Any, app: Any) -> Answer:
    """``payload`` sent to ``action`` with a query it takes."""

    takes = DECLARED[action].query.parameters()
    query = {name: value for name, value in (("controller-id", "example"), ("operation", "1")) if name in takes}
    return request(f"/{action}", query=query, body=json.dumps(payload).encode(), app=app)


# One payload each action takes, conforming to the contract, with a string in
# every place a provider's words can arrive.
EXAMPLES: dict[str, Any] = {
    "keep-grant": {
        "person": 1,
        "was": None,
        "now": "hq2.00000000.Zmlyc3Q",
        "account": None,
    },
    "report": {
        "success": True,
        "observed_generation": 1,
        "status": {"note": "Applied.", "consumers": [{"consumer": "example-proxy"}]},
        "conditions": [{"type": "Ready", "status": True, "reason": "Applied", "message": "Applied."}],
        "message": "Applied.",
    },
    "renew": {
        "events": [
            {
                "host": "app.example.com",
                "task": "Restart",
                "outcome": "changed",
                "message": "Restarted.",
                "warnings": [],
                "data": "",
            }
        ]
    },
    "connections": [
        {
            "connection_ref": "example-dns",
            "provider": "adguard",
            "endpoint": "https://dns.example.com",
            "manages": True,
            "probed": True,
            "ok": True,
            "detail": "Authenticated.",
            "reaches": [],
        }
    ],
    "inventory": {
        "adguard.rewrite": {
            "ok": True,
            "records": [{"domain": "app.example.com", "answer": "192.0.2.10", "enabled": True}],
        }
    },
    "steps": [{"subject": "example-dns", "step": "adguard.rewrite:reconcile", "reason": "refused"}],
    "analytics-plan": [{"site_tag": "tag", "connection_ref": "example-api"}],
    "events": {
        "source": "worker",
        "events": [
            {
                "provider": "github_app",
                "event": "push",
                "subject": "example/app",
                "delivery_id": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
                "received_at": "2026-01-15T12:00:00Z",
                "token": "logout",
            }
        ],
    },
    "analytics": {
        "sites": [
            {
                "site_tag": "tag",
                "host": "example.com",
                "connection_ref": "example-api",
                "start": "2026-08-12",
                "end": "2026-08-12",
                "rows": [
                    {
                        "dimension": "path",
                        "value": "/about/",
                        "date": "2026-08-12",
                        "pageviews": 3,
                        "visits": 2,
                        "sample_interval": 1,
                    }
                ],
                "vitals": [],
            }
        ]
    },
    "glance": [
        {
            "panel_id": "weather",
            "as_of": "2026-08-12T00:00:00+00:00",
            "weather": {
                "point": "41.8781,-87.6298",
                "city": "Fairview",
                "hours": [{"start": "2026-08-12T01:00:00+00:00", "name": "Tonight", "forecast": "Clear"}],
                "alerts": [{"event": "Heat Advisory", "headline": "Heat Advisory until 8 PM", "severity": "Moderate"}],
            },
        }
    ],
}
