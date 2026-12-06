"""What Content holds that waits on a person: drafts not published, and published pieces with no doc."""

from datetime import date

from django.db.models import Count

from hq.platform.application.findings.model import FindingRule
from hq.platform.application.findings.steps import Do, Yours
from hq.platform.application.records.findings import Backlog, backlog, named

from .models import ContentItem


def _newest_draft() -> date:
    """When the newest draft was begun."""

    return ContentItem.objects.filter(status=ContentItem.Status.DRAFT).latest("created_at").created_at


RULES: tuple[FindingRule, ...] = (
    backlog(
        "content-drafts",
        "Unpublished drafts",
        Backlog(
            one="draft is not published",
            many="drafts are not published",
            counts="Drafts",
            opens_as="Open drafts",
            route="content:list",
            query={"status": "draft"},
            named=lambda: named(ContentItem.objects.filter(status=ContentItem.Status.DRAFT).order_by("-created_at")),
            # A new draft is news again; another word in one already told of is not.
            occurrence=_newest_draft,
        ),
        remedy=Yours(
            Do("Finish each draft and publish it, or delete it.", label="Finish or delete each draft"),
            "Only you decide when a piece is ready.",
        ),
        bar="a draft is not published",
    ),
    backlog(
        "content-undocumented",
        "Published with no doc",
        Backlog(
            one="published piece has no doc linked",
            many="published pieces have no doc linked",
            counts="Published with no doc",
            opens_as="Link a doc",
            route="content:list",
            query={"no_docs": "1"},
            # Published only: a draft already has its own finding and is too
            # early to be missing documentation.
            count=lambda: (
                ContentItem.objects.filter(status=ContentItem.Status.PUBLISHED)
                .annotate(doc_count=Count("related_documentation"))
                .filter(doc_count=0)
                .count()
            ),
        ),
        remedy=Yours(
            Do("Link each published piece to its doc.", label="Link each piece to its doc"),
            "Only you know which doc a piece belongs with.",
        ),
        bar="a published piece has no doc linked",
    ),
)
