"""The page frame, for extension views (docs/Plugins.md, Shared UI contract).

A page declares its head and returns what it shows as its ``body``
(PageMixin), each part one of ``page_body``'s, and writes no template; a page
of one record its resource reads is a ``RecordPageMixin``, which ends with
``closing``. An action is a
``PageAction``, a command's from ``PageAction.of`` its ``hq_sdk.workflows.Press``, or an
``Ask``, the control ``hq_sdk.outbound.ask`` makes for declared work.
``built_from`` links an overview to its project.
"""

from hq.domains.projects.services import built_from
from hq.platform.application.asks import Ask
from hq.platform.application.page_body import Band, Body, Confirm, Empty, Form, Notice, Part, Section, charted
from hq.platform.application.page_drawings import (
    insights_drawn,
    job_drawn,
    month_drawn,
    strip_drawn,
    tabbed,
    week_drawn,
)
from hq.platform.application.pages import Crumb, PageAction, PageDialog, PageMixin
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.short_lists import queued

__all__ = [
    "Ask",
    "Band",
    "Body",
    "Confirm",
    "Crumb",
    "Empty",
    "Form",
    "Notice",
    "PageAction",
    "PageDialog",
    "PageMixin",
    "Part",
    "RecordPageMixin",
    "Section",
    "built_from",
    "charted",
    "insights_drawn",
    "job_drawn",
    "month_drawn",
    "queued",
    "strip_drawn",
    "tabbed",
    "week_drawn",
]
