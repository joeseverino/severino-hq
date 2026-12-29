"""The controller bridge as an ASGI application: the contract's actions over HTTP.

Built from ``ACTIONS``, each declaring its path, its query and its payload, as
the contract's paths are emitted from them. It has no login, session or CSRF check, because reaching its private
Unix socket is the authorization: docs/Architecture.md#the-controller.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any, get_origin

from asgiref.sync import sync_to_async
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from hq.domains.control_plane.bridge_actions import (
    ACTIONS,
    EVENTS_ACTIONS,
    WORKER_ACTIONS,
    Action,
    Unread,
    controller_of,
    worded,
)
from hq.domains.control_plane.bridge_contract import declared_names
from hq.domains.control_plane.secret_shapes import struck
from hq.platform.application.derived_store import together
from hq.platform.application.input_errors import pydantic_refusal
from hq.platform.application.security import CONTROLLER_INTERFACE
from hq.platform.core import strict_json
from hq.platform.core.doorway import BoundDoor
from hq.platform.core.outside_requests import thread_of_its_own
from hq_bridge.protocol import MAX_BODY_BYTES

logger = logging.getLogger("severino.bridge")

PROBLEM = "application/problem+json"
# What a problem's detail may carry of an error's own text.
DETAIL_LIMIT = 500


class Refused(Exception):
    """A bridge call HQ will not run, with the status that says why."""

    def __init__(self, status: HTTPStatus, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def problem(status: HTTPStatus, detail: str) -> Response:
    body = {"title": status.phrase, "status": int(status), "detail": detail[:DETAIL_LIMIT]}
    return Response(json.dumps(body), status_code=int(status), media_type=PROBLEM)


def parameters_of(action: Action, request: Request) -> dict[str, Any]:
    """The request's query as the action's ``query`` declares it; anything else is refused."""

    given = {name: request.query_params.getlist(name) for name in request.query_params}
    repeated = {name for name, field in action.query.parameters().items() if get_origin(field.annotation) is list}
    try:
        parsed = action.query.model_validate(
            {name: values if name in repeated or len(values) > 1 else values[0] for name, values in given.items()}
        )
    except ValidationError as exc:
        raise Refused(
            HTTPStatus.BAD_REQUEST, pydantic_refusal(f"The {action.name} query", exc.errors()).message
        ) from exc
    return parsed.model_dump(by_alias=True)


async def _body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise Refused(HTTPStatus.CONTENT_TOO_LARGE, "The payload is larger than the bridge accepts.")
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > limit:
            raise Refused(HTTPStatus.CONTENT_TOO_LARGE, "The payload is larger than the bridge accepts.")
    return bytes(received)


async def payload_of(action: Action, request: Request) -> Any:
    raw = await _body(request, MAX_BODY_BYTES)
    if action.body is None:
        if raw:
            raise Refused(HTTPStatus.BAD_REQUEST, f"{action.name} takes no payload.")
        return None
    try:
        # Parsed as every door parses a request: a repeated member is refused.
        return strict_json.loads(raw)
    except ValueError as exc:
        raise Refused(HTTPStatus.BAD_REQUEST, "The payload is not JSON.") from exc


def _refuse_secrets(action: Action, parameters: dict[str, Any]) -> None:
    """A query holding a secret is refused: only the controller writes one,
    and an identifier struck would name something else."""

    strikes = struck(parameters, declared_names())[1]
    if strikes:
        pointer, what = strikes[0]
        raise Refused(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f"The {action.name} query at {pointer} holds {what}, and HQ takes in no secret.",
        )


@together()
def _run(action: Action, parameters: dict[str, Any], payload: Any) -> bytes:
    try:
        return json.dumps(action.serve(parameters, payload), sort_keys=True).encode()
    except Unread as exc:
        raise Refused(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc


def _refused(action: Action, controller_id: str, refusal: Refused) -> None:
    action.refused(controller_id, int(refusal.status), refusal.detail)


def endpoint(action: Action) -> Callable[[Request], Awaitable[Response]]:
    async def call(request: Request) -> Response:
        # Named only once the query is held to the contract and holds no secret.
        controller_id = ""
        try:
            parameters = parameters_of(action, request)
            _refuse_secrets(action, parameters)
            controller_id = controller_of(parameters)
            payload = await payload_of(action, request)
            # Calls in flight together each hold their own connection, and
            # SQLite orders their writes.
            async with thread_of_its_own():
                answer = await sync_to_async(_run)(action, parameters, payload)
        except Refused as refusal:
            async with thread_of_its_own():
                await sync_to_async(_refused)(action, controller_id, refusal)
            return problem(refusal.status, refusal.detail)
        except ClientDisconnect:
            return problem(HTTPStatus.BAD_REQUEST, "The caller went away.")
        except ValueError as exc:
            # What an action raises for input it will not take, said in its
            # own words. A value it repeats is one the controller sent, struck
            # of every secret at the door above, so the echo holds none.
            return problem(HTTPStatus.BAD_REQUEST, worded(action.name, exc))
        except Exception:  # Errors keeps the traceback
            # Its text can be anything inside HQ: a query, a path, a value.
            logger.exception("bridge.action_failed action=%s", action.name)
            return problem(
                HTTPStatus.INTERNAL_SERVER_ERROR, f"HQ failed running {action.name}; its Errors page holds why."
            )
        if len(answer) > MAX_BODY_BYTES:
            return problem(HTTPStatus.INTERNAL_SERVER_ERROR, "The answer is larger than the bridge sends.")
        return Response(answer, media_type="application/json")

    return call


class UnixSocketOnly:
    """Refuse a request that did not arrive on a Unix socket.

    ASGI names a Unix listener as ``(path, None)`` and a network listener as
    ``(host, port)``. The bridge has no other authentication, so a request with
    a port, or with no listener named at all, is not served.
    """

    def __init__(self, application: ASGIApp) -> None:
        self.application = application

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        server = scope.get("server")
        if not server or server[1] is not None:
            await problem(HTTPStatus.FORBIDDEN, "The bridge is served on its Unix socket only.")(scope, receive, send)
            return
        await self.application(scope, receive, send)


async def _http_error(request: Request, exc: Exception) -> Response:
    del request
    status = HTTPStatus(exc.status_code) if isinstance(exc, HTTPException) else HTTPStatus.INTERNAL_SERVER_ERROR
    return problem(status, "The bridge has no such action." if status == HTTPStatus.NOT_FOUND else status.phrase)


def bridge(actions: tuple[Action, ...]) -> UnixSocketOnly:
    """The bridge application serving ``actions``, each the path the contract emits from it.

    Served with ``ACTIONS``, ``WORKER_ACTIONS`` and ``EVENTS_ACTIONS``; a test hands actions that record they ran.
    """

    served = Starlette(
        routes=[Route(f"/{action.name}", endpoint(action), methods=["POST"]) for action in actions],
        exception_handlers={HTTPException: _http_error},
    )
    # Under an id of its own, which an error it logs is kept on Errors by.
    return UnixSocketOnly(BoundDoor(served, interface=CONTROLLER_INTERFACE, operation="bridge"))


# The controller's socket, HQ's playbook worker's and the event readers': each
# a socket of its own, so each, run as the same account, reaches only its lane.
application = bridge(ACTIONS)
worker_application = bridge(WORKER_ACTIONS)
events_application = bridge(EVENTS_ACTIONS)
