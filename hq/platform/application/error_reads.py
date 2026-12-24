"""The errors HQ kept of the requests it failed (``core.server_errors``), read by request id.

A traceback can carry configuration and data, so the read is the audit log's
(``READ_AUDIT_LOG``): an operator's, apart from the baseline READ a viewer and
an agent granted only READ hold.
"""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Annotated, Any, TypedDict

from django.db.models import Max

from hq.platform.core.models import ServerError, exception_class

from . import releases
from .alike import alike
from .answer_fields import DateTime, PageUrl
from .answers.page import ResourceCollection
from .describe import Describe
from .display_words import Code
from .doors import Attribution
from .integration_specs import DetailRead, ListRead, ListSort, ResourceSpec
from .labels import Listed
from .moments import moment
from .projection import guarded, iso, page_of
from .quoted import Quoted
from .record_errors import RecordNotFound
from .resources import BoundedQuery, SearchText
from .search_contracts import SearchDefinition
from .security import Capability
from .tables import Cell, Field

SERVER_ERRORS = "server_errors"


class ServerErrorQuery(BoundedQuery):
    query: SearchText = None


class ServerErrorItem(TypedDict):
    """One request HQ failed with an unhandled error: where, for whom, and what was raised."""

    error_id: Annotated[str, Describe("What its page names it by: its request's id for that request's first error.")]
    request_id: Annotated[str, Describe("The id of the request that raised it, which its error page printed.")]
    url: PageUrl
    occurred_at: Annotated[str, DateTime(), Describe("When it failed, an ISO 8601 date-time.")]
    method: Annotated[str, Describe("The request's HTTP method.")]
    path: Annotated[str, Describe("The path it asked for, without its query.")]
    by: Annotated[
        str,
        Describe(
            "Who asked, and through which interface, as the audit log names them. Empty when nobody was signed in."
        ),
    ]
    exception: Annotated[str, Describe("The exception raised, by its module and class.")]
    message: Annotated[str, Describe("What the exception said; empty when it said nothing.")]
    release: Annotated[
        releases.ReleaseLink | None,
        Describe("The release production ran when it failed; null where GitHub keeps none."),
    ]


class RaisedWhileLive(ServerErrorItem):
    """An error once for the requests that raised it alike, and the release that fixed it."""

    repeated: str
    fixed_by: releases.ReleaseLink | None


class ServerErrorRecord(ServerErrorItem):
    """One error whole: its row, and the traceback its log line carries."""

    traceback: Annotated[str, Describe("The traceback, as the log line carries it; it holds no frame's values.")]


# The facts of an error, as its row and its page say them.
REQUEST_ID = Field[ServerErrorItem]("Request id", lambda e: Code(e["request_id"]))
RAISED = Field[ServerErrorItem](
    "Exception",
    lambda e: Quoted(e["exception"]),
    brief=lambda e: Cell(exception_class(e["exception"]), e["url"], role="data"),
    kind="prose",
)
MESSAGE = Field[ServerErrorItem]("Message", lambda e: Quoted(e["message"]), kind="prose", cut=True)
REQUEST = Field[ServerErrorItem](
    "Request", lambda e: Listed(e["method"], Code(e["path"]), join="spaced"), kind="prose", cut=True
)
BY = Field[ServerErrorItem]("By", lambda e: e["by"], kind="prose")
# The release production ran when it failed.
RELEASE = Field[ServerErrorItem](
    "Release",
    lambda e: Cell(Code(e["release"]["short"]), e["release"]["url"], readout=True) if e["release"] else None,
    kind="identifier",
)
WHEN = Field[ServerErrorItem]("When", lambda e: moment(e["occurred_at"]), sort="occurred_at")


def _item(error: ServerError, live_at: Callable[[Any], Any]) -> ServerErrorItem:
    who = Attribution(error.user.get_username() if error.user else error.actor, error.interface, through=error.actor)
    return {
        "error_id": error.error_id,
        "request_id": error.request_id,
        "url": error.get_absolute_url(),
        "occurred_at": iso(error.occurred_at),
        "method": error.method,
        "path": error.path,
        "by": who.asker if who else "",
        "exception": error.exception,
        "message": error.message,
        "release": releases.link(found) if (found := live_at(error.occurred_at)) is not None else None,
    }


def list_errors(*, limit: int = 50) -> ResourceCollection:
    """The errors kept, newest first."""

    live_at = releases.timeline().live_at
    return page_of(guarded(ServerError.objects.select_related("user")), limit, each=lambda error: _item(error, live_at))


def while_live(release: Mapping[str, Any], *, limit: int = 50) -> list[RaisedWhileLive]:
    """Each error raised while ``release`` was live, once (``alike``): its
    newest request, how often and since when, and the release that went live
    after it was last raised anywhere, where none has raised it since."""

    line = releases.timeline()
    runs = alike(
        releases.errors_while_live(release).select_related("user"),
        said=lambda error: (error.exception, error.message, error.path),
        at=lambda error: error.occurred_at,
    )[:limit]
    raised = {
        (exception, message, path): at
        for exception, message, path, at in ServerError.objects.filter(
            exception__in={run.item.exception for run in runs}, path__in={run.item.path for run in runs}
        )
        .values("exception", "message", "path")
        .annotate(at=Max("occurred_at"))
        .values_list("exception", "message", "path", "at")
    }
    return [
        {
            **_item(run.item, line.live_at),
            "repeated": run.repeated,
            "fixed_by": _fixed_by(line, raised.get((run.item.exception, run.item.message, run.item.path))),
        }
        for run in runs
    ]


def _fixed_by(line: releases.Timeline, last: datetime | None) -> releases.ReleaseLink | None:
    """The release that went live after ``last``, where one did."""

    if last is None:
        return None
    after = [item for item in line.deployments if (window := line.window(item)) is not None and window[0] > last]
    return releases.link(after[-1]) if after else None


def get_error(error_id: str) -> ServerErrorRecord:
    """One error by its id."""

    error = ServerError.objects.select_related("user").filter(error_id=error_id).first()
    if error is None:
        raise RecordNotFound("No error is kept for that id.")
    return {**_item(error, releases.timeline().live_at), "traceback": error.traceback}


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            SERVER_ERRORS,
            "Errors",
            "The unhandled errors of the requests HQ failed, each by its id, with its traceback.",
            Capability.READ_AUDIT_LOG,
            listing=ListRead(
                list_errors,
                ServerErrorQuery,
                ServerErrorItem,
                sorts=ListSort.both("-occurred_at", "Newest error", "Oldest error"),
            ),
            detail=DetailRead(get_error, example="c2cfb816eef73708fc2d71fa36d3fe3e"),
            identifier="error_id",
            # A request id pasted into HQ's search finds its error; the traceback is never indexed.
            search=SearchDefinition.of(
                ServerError,
                "error_id",
                ("message",),
                identifiers=("error_id", "request_id", "path"),
                title_field="exception",
                badge_field="method",
                timestamp_field="occurred_at",
            ),
            web_route="errors:list",
        ),
    )
