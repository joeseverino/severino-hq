"""The errors HQ kept of the requests it failed, and one of them whole."""

from collections.abc import Sequence
from dataclasses import replace
from typing import cast, override

from django.views.generic import TemplateView

from hq.platform.application.alike import Alike
from hq.platform.application.display_words import Code
from hq.platform.application.error_reads import (
    BY,
    MESSAGE,
    RAISED,
    RELEASE,
    REQUEST,
    REQUEST_ID,
    SERVER_ERRORS,
    WHEN,
    ServerErrorItem,
    ServerErrorRecord,
    causes,
)
from hq.platform.application.labels import Listed
from hq.platform.application.moments import moment
from hq.platform.application.page_body import Readout, Section
from hq.platform.application.record_pages import RecordListMixin, RecordPageMixin
from hq.platform.application.security import Capability
from hq.platform.application.tables import Below, Cell, DataTable, Field, facts, quiet

from .models import exception_class

type Cause = Alike[ServerErrorItem]


def _raised(run: Cause) -> Cell:
    """The exception, leading to its newest error, and on the row's open line each request it failed."""

    each = tuple(
        Cell(
            Code(f"{error['method']} {error['path']}"),
            error["url"],
            readout=True,
            parts=Listed(*quiet(error["by"]), Cell(moment=moment(error["occurred_at"]), muted=True)),
        )
        for error in run.items
    )
    return replace(RAISED.cell(run.item), below=(Below("Requests", each),))


CAUSES = (
    Field[Cause]("Exception", _raised, kind="prose"),
    Field[Cause]("Message", lambda run: MESSAGE.cell(run.item), kind="prose"),
    Field[Cause]("Times", lambda run: str(run.count), kind="numeric"),
    Field[Cause]("Last seen", lambda run: run.latest),
    Field[Cause]("First seen", lambda run: run.earliest),
    Field[Cause]("Release", lambda run: RELEASE.cell(run.item), kind="identifier"),
)


class ServerErrorListView(RecordListMixin, TemplateView):
    """The errors kept (the ``server_errors`` list read), each cause once, the newest first."""

    # A traceback can carry configuration and data: read as the audit log is.
    required_capability = Capability.READ_AUDIT_LOG
    resource = SERVER_ERRORS
    page_title = "Errors"

    @override
    def body(self) -> tuple[DataTable, ...]:
        found = causes(cast("Sequence[ServerErrorItem]", self.records))
        return (DataTable.of(self.page_title, CAUSES, found, region={"empty": "No errors kept."}),)


class ServerErrorView(RecordPageMixin, TemplateView):
    """One error whole: where and for whom it failed, what was raised, and its traceback."""

    resource = SERVER_ERRORS
    record: ServerErrorRecord

    @override
    def get_page_title(self) -> str:
        return exception_class(self.record["exception"])

    @override
    def body(self) -> tuple[Section, ...]:
        record = self.record
        return (
            Section("Error", facts(record, REQUEST_ID, WHEN, REQUEST, RELEASE, BY, RAISED, MESSAGE)),
            Section("Traceback", Readout(record["traceback"])),
        )
