"""Content's own figures for the dashboard: its card, and the drafts and writeups it lists."""

from typing import Any

from hq.platform.application.card_items import Counted
from hq.platform.application.derivations import derivation
from hq.platform.application.projection import iso, projected
from hq.platform.application.routes import reverse
from hq.platform.application.sections import CALENDAR_ROWS, Card, card
lazy from hq.platform.application.entity_links import entity_link, page_url
lazy from hq.platform.application.linked import Linked
lazy from hq.platform.application.moments import stamp_day
lazy from hq.platform.application.page_body import Section
lazy from hq.platform.application.references import Kind
lazy from hq.platform.application.security import Principal
lazy from hq.platform.application.short_lists import short_list
lazy from hq.platform.application.tables import Cell, Said
lazy from hq.platform.application.ui import counted
lazy from hq.platform.application.url_query import with_query

from .models import ContentItem


def draft_content():
    return ContentItem.objects.filter(status=ContentItem.Status.DRAFT)


def published_content():
    return ContentItem.objects.filter(status=ContentItem.Status.PUBLISHED)


@projected
def content_reading() -> dict[str, int]:
    return {
        "drafts": draft_content().count(),
        "published": published_content().count(),
    }


def content() -> tuple[Card, ...]:
    reading = content_reading()
    if not reading["drafts"] and not reading["published"]:
        return ()
    return card(
        id="hq.content.drafts",
        label=Counted(reading["drafts"], "Draft"),
        url=f"{reverse('content:list')}?status=draft",
        detail=f"{reading['published']} published" if reading["published"] else "",
    )


def _content(item: ContentItem) -> dict[str, Any]:
    return {
        "slug": item.slug,
        "title": item.title,
        "content_type_label": item.get_content_type_display(),
        "published_url": item.published_url,
        "published_at": iso(item.published_at),
    }


def _panel_rows() -> tuple[bool, list[dict[str, Any]]]:
    """Whether there are drafts, and the first of them by title (a writeup
    keeps no time of its own until it is published), else what was last published."""

    if drafts := [_content(item) for item in draft_content().order_by("title")[:CALENDAR_ROWS]]:
        return True, drafts
    return False, [_content(item) for item in published_content().order_by("-published_at", "title")[:CALENDAR_ROWS]]


@derivation("dashboard.publishing", reads=("content.ContentItem",))
def _publishing() -> dict[str, Any]:
    drafting, rows = _panel_rows()
    return {"drafts": content_reading()["drafts"] if drafting else 0, "rows": rows}


def panel(*, principal: Principal) -> Section:
    """Drafts, or with none, what was last published."""

    found = _publishing()
    every = reverse("content:list")
    if found["drafts"]:
        rows: list[tuple[Said, ...]] = [
            (Cell.of(entity_link(Kind.WRITEUP, row["slug"], label=row["title"])), row["content_type_label"])
            for row in found["rows"]
        ]
        more = Linked(counted(found["drafts"], "draft"), with_query(every, {"status": "draft"}))
    else:
        rows = [
            (
                Linked(row["title"], row["published_url"] or page_url(Kind.WRITEUP, row["slug"])),
                stamp_day(row["published_at"]),
            )
            for row in found["rows"]
        ]
        more = Linked("All content", every)
    return Section("Publishing", short_list("Publishing", rows), counted=False, more=more)
