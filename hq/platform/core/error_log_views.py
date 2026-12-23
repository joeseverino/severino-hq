"""The errors HQ kept of the requests it failed, and one of them whole."""

from typing import override

from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application.error_reads import (
    BY,
    MESSAGE,
    RAISED,
    RELEASE,
    REQUEST,
    REQUEST_ID,
    SERVER_ERRORS,
    WHEN,
    ServerErrorRecord,
)
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.page_body import Readout, Section
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.security import Capability
from hq.platform.application.tables import facts

from .models import ServerError, exception_class


class ServerErrorListView(ListPageMixin, TemplateView):
    """The errors kept, newest first: the ``server_errors`` list read."""

    # A traceback can carry configuration and data: read as the audit log is.
    required_capability = Capability.READ_AUDIT_LOG
    resource = SERVER_ERRORS
    # The rows are the read's; a kept error is what a derived page fills it with.
    model = ServerError
    page_title = "Errors"
    page_size = 50
    table_empty = "No errors kept."
    table_empty_remedy = False
    table_columns = (RAISED, MESSAGE, REQUEST, BY, RELEASE, WHEN)


class ServerErrorView(RecordPageMixin, TemplateView):
    """One error whole: where and for whom it failed, what was raised, and its traceback."""

    resource = SERVER_ERRORS
    record: ServerErrorRecord
    page_trail = (("Errors", reverse_lazy("errors:list")),)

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
