"""The requests HQ failed, kept as a running HQ keeps them (``server_errors``), so Errors and an error's page draw."""

import linecache
import logging
from datetime import timedelta

from django.test import RequestFactory

from hq.platform.core import server_errors
from hq.platform.core.attribution import outside_every_door
lazy from hq.platform.core.models import ServerError

from .names import back, hexed

# The file whose view failed, where HQ's image keeps it, and the line it failed on.
_VIEWS, _LINE = "/app/hq/domains/calendars/feeds.py", 148
# Each failure: the request, how long ago, and the view that raised, compiled
# under a file of its own so its traceback names no path of the machine building it.
# One cause that failed several requests, each named in its words, on a release since replaced.
FAILURES = tuple(
    (
        "get",
        path,
        timedelta(days=7, minutes=ago),
        f"def view():\n    raise ValueError('GET {path} read a calendar feed that holds no VEVENT.')\n",
    )
    for path, ago in (("/calendar/", 0), ("/", 2), ("/calendar/", 3))
)


def _raised(source: str) -> Exception:
    names: dict[str, object] = {}
    source = "\n" * (_LINE - 2) + source
    # Its lines held as a file's, so the traceback quotes each frame's line.
    linecache.cache[_VIEWS] = (len(source), None, source.splitlines(keepends=True), _VIEWS)
    exec(compile(source, _VIEWS, "exec"), names)  # noqa: S102 - the estate's own fixed source
    try:
        names["view"]()  # type: ignore[operator]
    except Exception as raised:  # noqa: BLE001 - every example failure is kept alike
        # From the view down: the frame that called it is this module's.
        return raised.with_traceback(raised.__traceback__.tb_next if raised.__traceback__ else None)
    raise AssertionError("An example view returned.")


def raised(owner, failures=FAILURES) -> None:
    for method, path, age, source in failures:
        request = getattr(RequestFactory(), method)(path)
        request.user = owner
        request.request_id = hexed("server error", path, str(age), length=32)
        with outside_every_door():
            server_errors.keep(logging.makeLogRecord({"request": request}), _raised(source))
        ServerError.objects.filter(request_id=request.request_id).update(occurred_at=back(age, path))
