"""Findings about HQ's own records: what a record section holds that waits on a person.

A backlog is one finding that counts its records (drafts not published,
expenses with no receipt), raised under the section that holds them and told only to a
reader of what that section declares (``FindingRule.domain``).
A record whose reference names nothing is one finding of its own.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date

from django.db.models import Count

from hq.domains.assets.models import Asset
from hq.domains.assets.specs import UNPRICED
from hq.domains.calendars.models import Entry
from hq.domains.contacts import inbox
from hq.domains.content.models import ContentItem
from hq.domains.expenses.models import Expense
from hq.domains.expenses.specs import NO_RECEIPT
from hq.domains.receipts.models import Receipt
from hq.domains.receipts.specs import UNLINKED
from hq.platform.application.routes import reverse
from hq.platform.application.url_query import with_query

from ..entity_links import EntityLink, entity_link
from ..findings.model import Finding, FindingEstate, FindingRule, Notice, opens
from ..findings.steps import Do, Remedy, Yours
from ..references import naming_nothing
from ..tone import Tone
from ..ui import counted

# How many of a backlog's things a finding says by name before it counts the rest.
MOST_NAMED = 3

CONTENT_DRAFTS = "content-drafts"
CONTENT_UNDOCUMENTED = "content-undocumented"
CONTACTS_UNREAD = "contacts-unread"
EXPENSES_WITHOUT_RECEIPTS = "expenses-without-receipts"
RECEIPTS_UNLINKED = "receipts-unlinked"
ASSETS_MISSING_PURCHASE = "assets-missing-purchase"


@dataclass(frozen=True, slots=True)
class _Backlog:
    """What a section's backlog counts, and how its one finding says it.

    The title is the count and what is true of them, said whole for ``one``
    and for ``many``. ``named`` reads the records themselves, which then are
    the count: the first few are said by name, each a link to its own page
    with its ``detail`` beside it, and the rest are a count."""

    one: str
    many: str
    counts: str
    opens_as: str
    route: str
    query: Mapping[str, str]
    count: Callable[[], int] | None = None
    named: Callable[[], tuple[EntityLink, ...]] | None = None
    # Why the backlog matters, said where none of its records are named.
    why: str = ""
    # Work in hand rather than a problem to fix: the occurrence its notice
    # tells of, read when it is raised.
    occurrence: Callable[[], date | str] | None = None

    def found(self, rule: str) -> tuple[Finding, ...]:
        named = self.named() if self.named is not None else ()
        count = len(named) if self.named is not None else self.count() if self.count is not None else 0
        if not count:
            return ()
        first = named[:MOST_NAMED]
        more = count - len(first)
        names = ", ".join(f"{link.label} ({link.detail})" if link.detail else link.label for link in first) + (
            f" and {counted(more, 'other')}" if first and more > 0 else ""
        )
        return (
            Finding(
                rule=rule,
                subject="",
                claim=counted(count, self.one, self.many),
                severity=Tone.ATTENTION,
                explanation=self.why,
                evidence=((self.counts, names),) if names else (),
                primary=opens(self.opens_as, with_query(reverse(self.route), self.query)),
                offers=tuple(opens(link.label, link.url) for link in first if link.url),
                count=count,
                notice=Notice(self.occurrence()) if self.occurrence is not None else None,
            ),
        )


def _backlog(rule: str, title: str, backlog: _Backlog, *, domain: str, remedy: Remedy, bar: str) -> FindingRule:
    """The rule of a section's backlog: one finding when the section holds records to work on, none when it holds none."""

    def detect(_estate: FindingEstate) -> tuple[Finding, ...]:
        return backlog.found(rule)

    return FindingRule(
        rule,
        title,
        Tone.ATTENTION,
        detect,
        remedy=remedy,
        bars={Tone.ATTENTION: bar},
        domain=domain,
        gathered=True,
    )


def _named(records) -> tuple[EntityLink, ...]:
    """Each record by the name it goes by, linked to its own page."""

    return tuple(
        EntityLink(getattr(record, "label", None) or str(record), record.get_absolute_url()) for record in records
    )


def _newest_draft() -> date:
    """When the newest draft was begun."""

    return ContentItem.objects.filter(status=ContentItem.Status.DRAFT).latest("created_at").created_at


def _unread() -> int:
    """Unread submissions from the public site, as the last read of its store
    left them. An unreachable store reports nothing outstanding: the outage is
    its connection's to report."""

    return inbox.unread()[0]


def _unpriced() -> tuple[EntityLink, ...]:
    """Each active asset with no purchase date or no cost, by name, with which it lacks."""

    found = Asset.objects.filter(UNPRICED.keeps).order_by("item_name")
    return tuple(
        replace(entity_link("asset", slug, label=name), detail=_lacks(bought is None, cost is None))
        for name, slug, bought, cost in found.values_list("item_name", "slug", "purchase_date", "total_cost")
    )


def _lacks(date: bool, cost: bool) -> str:
    return {(True, True): "no purchase date or cost", (True, False): "no purchase date"}.get((date, cost), "no cost")


def _links_to_nothing(rule: str, model: type) -> FindingRule:
    """The rule of a record section whose rows may link to something HQ no longer has: one finding per row."""

    def detect(_estate: FindingEstate) -> tuple[Finding, ...]:
        return tuple(
            Finding(
                rule=rule,
                subject="",
                part=found.key,
                claim=found.title,
                severity=Tone.ATTENTION,
                explanation="What it links to is no longer in HQ.",
                primary=opens("Open record", found.url),
            )
            for found in naming_nothing(model)
        )

    return FindingRule(
        rule,
        "Links to nothing",
        Tone.ATTENTION,
        detect,
        remedy=Yours(
            Do("Choose something else for the link, or clear it.", label="Choose something else"),
            "Only you know what the record was meant to name.",
        ),
        bars={Tone.ATTENTION: "a record links to something HQ no longer has"},
        domain={Expense: "hq.expenses", Asset: "hq.assets", Entry: "hq.calendar"}[model],
        gathered=True,
    )


# The rules this module raises, beside what each counts.
RULES: tuple[FindingRule, ...] = (
    _backlog(
        CONTENT_DRAFTS,
        "Unpublished drafts",
        _Backlog(
            one="draft is not published",
            many="drafts are not published",
            why="Nobody can read a draft until it is published.",
            counts="Drafts",
            opens_as="Open drafts",
            route="content:list",
            query={"status": "draft"},
            named=lambda: _named(ContentItem.objects.filter(status=ContentItem.Status.DRAFT).order_by("-created_at")),
            # A new draft is news again; another word in one already told of is not.
            occurrence=_newest_draft,
        ),
        domain="hq.content",
        remedy=Yours(
            Do("Finish each draft and publish it, or delete it.", label="Finish or delete each draft"),
            "Only you decide when a piece is ready.",
        ),
        bar="a draft is not published",
    ),
    _backlog(
        CONTENT_UNDOCUMENTED,
        "Published with no doc",
        _Backlog(
            one="published piece has no doc linked",
            many="published pieces have no doc linked",
            why="A reader has nowhere to go from it for the detail.",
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
        domain="hq.content",
        remedy=Yours(
            Do("Link each published piece to its doc.", label="Link each piece to its doc"),
            "Only you know which doc a piece belongs with.",
        ),
        bar="a published piece has no doc linked",
    ),
    _backlog(
        CONTACTS_UNREAD,
        "Unread messages",
        _Backlog(
            one="unread message from the contact form",
            many="unread messages from the contact form",
            why="A message from the contact form has no reply yet.",
            counts="Unread",
            opens_as="Read messages",
            route="contacts:list",
            query={"status": "unread"},
            count=_unread,
        ),
        domain="hq.contacts",
        remedy=Yours(
            Do("Read each message, and reply where one asks for it.", label="Read each message"),
            "A reply is yours to write.",
        ),
        bar="a message from the contact form is unread",
    ),
    _backlog(
        EXPENSES_WITHOUT_RECEIPTS,
        "Expenses with no receipt",
        _Backlog(
            one="expense has no receipt",
            many="expenses have no receipt",
            why="A deduction needs its receipt.",
            counts="With no receipt",
            opens_as="Attach receipts",
            route="expenses:list",
            query={NO_RECEIPT.name: "1"},
            named=lambda: _named(Expense.objects.filter(NO_RECEIPT.keeps).order_by("-date")),
        ),
        domain="hq.expenses",
        remedy=Yours(
            Do("Upload or attach the receipt for each expense.", label="Attach each receipt"),
            "A receipt is a file only you can hand HQ.",
        ),
        bar="an expense has no receipt, and a deduction needs its receipt",
    ),
    _links_to_nothing("expense-links-to-nothing", Expense),
    _backlog(
        RECEIPTS_UNLINKED,
        "Receipts attached to nothing",
        _Backlog(
            one="receipt is not attached to an expense or asset",
            many="receipts are not attached to an expense or asset",
            why="A receipt proves nothing until it is attached.",
            counts="Attached to nothing",
            opens_as="Attach receipts",
            route="receipts:list",
            query={UNLINKED.name: "1"},
            named=lambda: _named(Receipt.objects.filter(UNLINKED.keeps).order_by("-uploaded_at")),
        ),
        domain="hq.receipts",
        remedy=Yours(
            Do("Attach each receipt to the expense or asset it proves.", label="Attach each receipt to its record"),
            "Only you know what a receipt was for.",
        ),
        bar="a receipt is attached to nothing",
    ),
    _backlog(
        ASSETS_MISSING_PURCHASE,
        "Assets with no purchase date or cost",
        _Backlog(
            one="asset has no purchase date or cost",
            many="assets have no purchase date or cost",
            counts="With no purchase date or cost",
            opens_as="Fill in details",
            route="assets:list",
            query={UNPRICED.name: "1"},
            named=_unpriced,
        ),
        domain="hq.assets",
        remedy=Yours(
            Do("Fill in each asset's purchase date and cost.", label="Fill in each purchase date"),
            "Only you have the receipt that says them.",
        ),
        bar="an active asset lacks the purchase date or cost depreciation needs",
    ),
    _links_to_nothing("asset-links-to-nothing", Asset),
    _links_to_nothing("event-links-to-nothing", Entry),
)
