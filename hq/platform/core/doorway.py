"""The bindings that name nobody yet, where a request or a process first
arrives. Each starts an operation of its own, so only the doors import this
module (lint:imports); everywhere else binds who acts (``bindings``).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from . import bound_operation, tracing
from .attribution import OperationContext


@contextmanager
def opened(*, interface: str, operation: str, operation_id: str) -> Iterator[None]:
    """An arrival through ``interface`` as one operation under
    ``operation_id``, by whoever it has signed in when each row is written."""

    with bound_operation.OPERATION.set(
        OperationContext(interface=interface, actor="", operation=operation, operation_id=operation_id)
    ):
        yield


def hold_thread(*, interface: str, operation: str) -> None:
    """Bind the calling thread for the rest of its life, under no id of its own,
    so each operation nested in it mints its own.

    For a test process, whose arrangement (a fixture, a sign-in) runs outside
    every door. A thread it starts inherits nothing, so work a door hands to a
    thread is still refused unless that door binds it.
    """

    bound_operation.OPERATION.set(OperationContext(interface=interface, actor="", operation=operation))


class BoundDoor:
    """An ASGI door beside Django's, binding each request where it arrives as
    the request middleware binds Django's: one operation, under the id its log
    lines carry, by whoever it signed in."""

    def __init__(self, app: Any, *, interface: str, operation: str) -> None:
        self.app = app
        self.interface = interface
        self.operation = operation

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with (
            tracing.trace(
                f"{scope['method']} {scope['path']}", **{"http.request.method": scope["method"]}
            ) as request_id,
            opened(interface=self.interface, operation=self.operation, operation_id=request_id),
        ):
            await self.app(scope, receive, send)
