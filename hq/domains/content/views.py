from dataclasses import replace
from datetime import timedelta
from typing import Any, override

from django.urls import reverse_lazy
from django.utils.functional import cached_property
from django.views.generic import (
    CreateView,
    DeleteView,
    TemplateView,
    UpdateView,
)

from hq.domains.analytics.services import CONTENT_TRAFFIC_DAYS, attach_traffic, item_traffic
from hq.domains.content.services import published_on
from hq.domains.docs_index.services import related_documents
from hq.platform.application import related
from hq.platform.application.absence import Absent
from hq.platform.application.action_links import Press
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, adding, dotted_html
from hq.platform.application.linked import Linked
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import Span, stamp_day, the_last
from hq.platform.application.page_body import Band, Section, Words
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.status_pill import status_pill
from hq.platform.application.tables import Cell, Fact, Field
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.core.writes import RecordDeleteMixin, RecordFormMixin, deletes

from .models import PAGE_TYPES, WRITEUP_TYPES, ContentItem


def _title(row) -> Cell:
    """The item's title, then on its line its live page, where it is published at a web address."""

    url = web_url(row["published_url"])
    live = Listed(Cell("Live", url, external=True) if url else None)
    return replace(Cell.of(entity_link("writeup", row["slug"], label=row["title"])), parts=live)


def _published(row) -> Cell:
    """The day it was published, or the day a draft is planned for."""

    day = Cell(moment=stamp_day(row["published_at"]), muted=True)
    if row["state"] != ContentItem.Status.DRAFT or not row["published_at"]:
        return day
    return Cell("Planned", muted=True, parts=Listed(day, join="spaced"))


DESCRIPTION = Field("Description", lambda row: Quoted(row["topic"] or ""), drop=1, quiet=True)


class _ContentSectionView(ListPageMixin, TemplateView):
    """One half of the registry, as a table.

    The registry is cut once, in ``content.models``. A section states which half
    it is and its heading; the rest of the table is the content list's own, read
    within the section's types, so the two cannot drift apart.
    """

    resource = "content"
    content_types: frozenset[str] = frozenset()
    heading = ""
    # What the head's button and the empty list call a new item here, and
    # the type its form opens on.
    # The words its new-item button says, a variant of content.create.
    new_variant = "writeup_or_page"
    new_type = ""
    table_empty = "No writeups or pages yet."
    table_selectable = True
    table_search_placeholder = "Search titles, topics, tags, and notes…"

    @override
    def get_page_title(self):
        return self.heading

    @override
    def get_page_actions(self):
        # The new-item form, opened on this section's type when it has one.
        opened = {"content_type": self.new_type} if self.new_type else {}
        return (PageAction.of(Press("content.create", given=opened, variant=self.new_variant), primary=True),)

    @cached_property
    def _held(self) -> tuple[tuple[str, str], ...]:
        """Each type this section holds with each address one is published at, in one read."""

        return tuple(
            ContentItem.objects.filter(content_type__in=self.content_types)
            .order_by()
            .values_list("content_type", "published_url")
            .distinct()
        )

    @cached_property
    def types_held(self) -> frozenset[str]:
        return frozenset(content_type for content_type, _url in self._held)

    @override
    def scope(self):
        # Only the types this half holds: one it is defined to exclude would
        # give back an empty table, which reads as "nothing published" rather
        # than as "wrong section". A section all of one type shows neither the
        # Type column nor its filter.
        return {"content_type": tuple(sorted(self.types_held or self.content_types))}

    @cached_property
    def table_columns(self) -> tuple[Field[Any], ...]:
        typed = (
            (Field("Type", sort="content_type", drop=6, value=lambda row: Cell(row["type_label"])),)
            if len(self.types_held) > 1
            else ()
        )
        return (
            Field("Title", sort="title", value=_title),
            *typed,
            Field("Status", sort="status", css="key-col", value=lambda row: Cell.state(row["state"])),
            DESCRIPTION,
            Field(
                f"Views ({Span(timedelta(days=CONTENT_TRAFFIC_DAYS))})",
                kind="numeric",
                drop=5,
                value=lambda row: Cell(
                    row["pageviews"] if isinstance(row["pageviews"], Absent) else str(row["pageviews"])
                ),
            ),
            Field(
                "Published",
                sort="published_at",
                drop=3,
                value=_published,
            ),
        )

    @override
    def row(self, item):
        return {
            **item,
            "state": ContentItem.Status(item["status"]),
            "type_label": ContentItem.Type(item["content_type"]).label,
        }

    @override
    def rows(self, items):
        # Traffic for the rows on this page only, in one query whatever its size.
        return attach_traffic(super().rows(items))

    @override
    def body(self):
        # Where the section is published, said once when it is all one site.
        site = published_on(url for _type, url in self._held)
        return (Cell.saying(Listed("Published on", site, join="spaced")) if site else None,)


class WriteupListView(_ContentSectionView):
    content_types = WRITEUP_TYPES
    heading = "Writeups"
    new_variant = "writeup"
    new_type = ContentItem.Type.ARTICLE.value
    table_empty = "No writeups yet."


class PageListView(_ContentSectionView):
    content_types = PAGE_TYPES
    heading = "Pages"
    new_variant = "page"
    new_type = ContentItem.Type.PAGE.value
    table_empty = "No pages yet."


class ContentListView(_ContentSectionView):
    """Both halves at once.

    The draft and needs-docs queues count across the whole registry, so they
    open here, where the number and the page agree; and a type no section
    claims (a video, say) stays visible here.
    """

    content_types = frozenset(ContentItem.Type)
    heading = "Content"


CONTENT_TRAIL = (("Content", reverse_lazy("content:list")),)


class ContentPage(PageMixin):
    """A page about one content item, or a new one: its trail runs back to the list."""

    model = ContentItem
    page_trail = CONTENT_TRAIL

    @override
    def trail_label(self, record):
        return record.title


class ContentDetailView(RecordPageMixin, TemplateView):
    page_trail = CONTENT_TRAIL
    resource = "content"
    model = ContentItem
    stored_related = ("related_projects", "related_assets", "related_documentation", "related_expenses")

    @override
    def body(self):
        item = self.stored
        documents = related_documents(
            item.related_documentation.all(), listed=item.related_projects.all(), sources=True
        )
        traffic = item_traffic(self.record["published_url"])
        within = f"in {the_last(timedelta(days=traffic['days']))}"
        # No visits is a fact about the page, said beside the others rather than in a card of its own.
        unvisited = traffic["path"] and not traffic["measured"]
        said = (
            DESCRIPTION.fact(self.record),
            Fact("Tags", Listed(*map(Cell.chip, self.record["tags"]), join="spaced")),
            Fact("Published URL", item.published_url, url=item.published_url),
            Fact("Published" if item.status == ContentItem.Status.PUBLISHED else "Planned date", item.published_at),
            Fact("Added to HQ", Cell(moment=item.created_at, muted=True)),
            Fact("Updated", Cell(moment=item.updated_at, muted=True)),
            Fact("Traffic", Cell(f"No visits {within}", muted=True) if unvisited else None),
        )
        visited = (Fact("Page views", traffic["pageviews"], within), Fact("Visits", traffic["visits"], within))
        analytics = with_query(reverse("analytics:overview"), {"days": traffic["days"]})
        return (
            Section("Writeup or page", said),
            Section("Traffic", Band(visited), more=Linked("All analytics", analytics))
            if traffic["path"] and traffic["measured"]
            else None,
            Section("Notes", Words(item.notes)),
            *related.related(
                related.links("Source document", documents.sources),
                related.projects(item.related_projects.all(), documents.projects),
                related.assets(item.related_assets.all()),
                related.expenses(item.related_expenses.all()),
                *documents.groups,
            ),
        )

    @override
    def get_page_title(self):
        return self.record["title"]

    @override
    def get_page_lede(self):
        status = ContentItem.Status(self.record["status"])
        # A published item's Published fact says so, and when.
        said = status == ContentItem.Status.PUBLISHED and self.record["published_at"]
        return dotted_html(
            ContentItem.Type(self.record["content_type"]).label,
            "" if said else status_pill(status),
        )

    @override
    def get_page_actions(self):
        record = self.record
        actions: list[PageAction | None] = []
        if record["published_url"]:
            actions.append(PageAction("Open live page", record["published_url"]))
        actions += [
            PageAction.of(Press("content.update", record["slug"])),
            PageAction.of(Press("content.delete", record["slug"])),
        ]
        return tuple(actions)


def noun_of(content_type: str) -> str:
    """What one item is called: a page or a writeup, as the two lists name them."""

    return "page" if content_type in PAGE_TYPES else "writeup"


class ContentCreateView(ContentPage, RecordFormMixin, CreateView):
    @cached_property
    def chosen_type(self) -> str:
        """The type the list this form was opened from holds, when it named one."""

        asked = self.request.GET.get("content_type", "")
        return asked if asked in ContentItem.Type.values else ""

    @override
    def get_initial(self):
        initial = super().get_initial()
        if self.chosen_type:
            initial["content_type"] = self.chosen_type
        return initial

    @override
    def get_page_title(self):
        return f"New {noun_of(self.chosen_type)}" if self.chosen_type else "New writeup or page"

    @override
    def get_form_verb(self):
        return adding(noun_of(self.chosen_type) if self.chosen_type else "writeup or page")


class ContentUpdateView(ContentPage, RecordFormMixin, UpdateView):
    @override
    def get_page_title(self):
        return f"Edit {noun_of(self.object.content_type)}"


class ContentDeleteView(ContentPage, RecordDeleteMixin, DeleteView):
    @override
    def get_page_title(self):
        return f"Delete {noun_of(self.object.content_type)}?"

    success_url = reverse_lazy("content:list")

    @override
    def consequences(self):
        return deletes(self.object.title, "from HQ permanently. The published page and its vault note stay.")
