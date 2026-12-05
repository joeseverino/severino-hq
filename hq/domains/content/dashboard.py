"""Content's own figures for the dashboard: its card, and the drafts and writeups it lists."""

from typing import Any

from hq.platform.application.card_items import Counted
from hq.platform.application.projection import iso, read_once
from hq.platform.application.routes import reverse
from hq.platform.application.sections import CALENDAR_ROWS, Card, card

from .models import ContentItem


def draft_content():
    return ContentItem.objects.filter(status=ContentItem.Status.DRAFT)


def published_content():
    return ContentItem.objects.filter(status=ContentItem.Status.PUBLISHED)


def content_reading() -> dict[str, int]:
    return read_once(
        "sections.content",
        lambda: {
            "drafts": draft_content().count(),
            "published": published_content().count(),
        },
    )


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


def drafts() -> list[dict[str, Any]]:
    """The drafts by title: a writeup keeps no time of its own until it is published."""

    return [_content(item) for item in draft_content().order_by("title")[:CALENDAR_ROWS]]


def recently_published() -> list[dict[str, Any]]:
    return [_content(item) for item in published_content().order_by("-published_at", "title")[:CALENDAR_ROWS]]
