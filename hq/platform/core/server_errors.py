"""Each unhandled error HQ logs while serving a request, kept where its request id reads it.

A handler on the root logger, as Django's ``AdminEmailHandler`` is on
``django.request``: an error record with a traceback, logged inside a request,
becomes a ``ServerError`` row of that request's id, one per failure. The traceback is
the text the log line carries (``LineFormatter``, which tells a validation
failure without the value sent), never a frame's locals. Writing it never
raises into the request and never changes its answer: a failure to record is
logged without a traceback, which this handler does not take, and dropped. A
speculative request records nothing, since the browser discards its error and
asks again.
"""

import hashlib
import logging
import traceback as tracebacks
import uuid
from typing import override

from django.db import transaction
from django.utils.text import Truncator

from hq.platform.core.columns import longest
lazy from hq.platform.application.answer_clock import FRAME, holding_nothing
lazy from hq.platform.application.request import context as request_context
lazy from hq.platform.application.request.identity import signed_in

from . import log_lines
from .demo_mode import stored_values
from .tracing import NO_TRACE
lazy from . import speculation
lazy from .attribution import bound
lazy from .models import ServerError

logger = logging.getLogger("severino.server_errors")

# The newest this many are kept; each write deletes what falls past them.
KEPT = 200
# A traceback past this many characters keeps its end, where the error is.
TRACEBACK_CHARS = 64 * 1024

_formatter = log_lines.LineFormatter()

# Each failure met while deriving that this process kept, by ``_grouped``.
# Deriving again meets the same failure, and a copy kept each time would move
# what a derivation reads (the findings count server errors), so the answer it
# failed in would never stand and every page would derive it again. Kept once
# per process, as Sentry groups one issue's events; a release starts a process
# of its own, so it keeps the failure again. The oldest is forgotten past
# DERIVING_KEPT, the most distinct failures one process's derivations raise.
DERIVING_KEPT = 1024
_DERIVING: dict[bytes, None] = {}


class ServerErrorHandler(logging.Handler):
    """Keeps each error record with a traceback that a request logged, the first of each request."""

    def __init__(self, level: int = logging.ERROR) -> None:
        super().__init__(level)

    @override
    def emit(self, record: logging.LogRecord) -> None:
        if not record.exc_info or record.exc_info[1] is None:
            return
        try:
            keep(record, record.exc_info[1])
        except Exception as exc:  # noqa: BLE001 - recording an error never fails the request it served
            logger.warning(
                "A server error was not recorded: %s",
                exc.__class__.__name__,
                extra={"event": "hq.server_error.unrecorded"},
            )


@stored_values()
def keep(record: logging.LogRecord, exc: BaseException) -> None:
    """Write ``exc`` as one of its request's errors, unless it was served outside a request or on a guess."""

    request = getattr(record, "request", None) or request_context.current()
    request_id = log_lines.request_id(record)
    if request_id == NO_TRACE or (request is not None and speculation.purpose(request)):
        return
    door = bound()
    user = signed_in(request) if request is not None else None
    if user is None and door is not None and door.person is not None:
        user = door.person()
    traceback = _formatter.formatException((type(exc), exc, exc.__traceback__))
    if len(traceback) > TRACEBACK_CHARS:
        traceback = "…" + traceback[-TRACEBACK_CHARS:]
    if FRAME.get() is not None:
        digest = _grouped(exc)
        if digest in _DERIVING:
            return
        if len(_DERIVING) >= DERIVING_KEPT:
            del _DERIVING[next(iter(_DERIVING))]
        _DERIVING[digest] = None
    # A failure met while deriving is the request's, never part of the answer.
    with holding_nothing(), transaction.atomic():
        kept = ServerError.objects.filter(request_id=request_id)
        # As Sentry keeps an event per exception with the request beside it: a
        # request's first error goes by its id, each other failure by one of its own.
        error_id = uuid.uuid4().hex if kept.exists() else request_id
        ServerError.objects.get_or_create(
            request_id=request_id,
            **ServerError.told(exc),
            defaults={
                "error_id": error_id,
                "method": str(getattr(request, "method", "") or "")[: longest(ServerError, "method")],
                "path": Truncator(str(getattr(request, "path", "") or "")).chars(longest(ServerError, "path")),
                "user": user if user is not None and user.is_authenticated else None,
                "actor": door.actor if door is not None else "",
                "interface": door.interface if door is not None else "",
                "traceback": traceback,
            },
        )
        prune()


def _grouped(exc: BaseException) -> bytes:
    """What tells one failure from another, as Sentry groups by stack: its
    class and each frame's file, function and line, never its words, which
    may carry an id or a time."""

    kind = type(exc)
    frames = (f"{frame.filename}:{frame.name}:{frame.lineno}" for frame in tracebacks.extract_tb(exc.__traceback__))
    return hashlib.sha256("\n".join((f"{kind.__module__}.{kind.__qualname__}", *frames)).encode()).digest()


def prune() -> int:
    """Delete every error past the newest ``KEPT``; return how many."""

    newest = ServerError.objects.order_by("-pk").values_list("pk", flat=True)
    oldest_kept = next(iter(newest[KEPT - 1 : KEPT]), None)
    if oldest_kept is None:
        return 0
    return ServerError.objects.filter(pk__lt=oldest_kept).delete()[0]
