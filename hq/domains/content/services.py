"""Content commands shared by the web, MCP, and CLI adapters."""

from dataclasses import dataclass
from functools import partial
from typing import Annotated, Any, TypedDict
lazy from urllib.parse import urlsplit

from pydantic import Field

from hq.domains.content.models import ContentItem
from hq.platform.application.answer_fields import AddedAt, PageUrl, RecordSlug, UpdatedAt
from hq.platform.application.command_fields import Describe, Names
from hq.platform.application.entity_links import EntityLink, entity_link
from hq.platform.application.projection import addressable, listing
from hq.platform.application.records.fields import Notes, PublishedAt, PublishedUrl, RecordId, one_of
from hq.platform.application.records.saves import Held, Link, linked_saver, row
from hq.platform.application.references import Kind
from hq.platform.application.sensitivity import safe_doc_ids
from hq.platform.application.web_addresses import web_url
lazy from hq.platform.application.published_sites import projects_by_hostname

# A writeup's fields as its command writes them and its row reads them back, each said once.
_TYPE = one_of(ContentItem.Type.values)
_STATUS = one_of(ContentItem.Status.values)
type ContentTitle = Annotated[str, Describe(api="What it is called.")]
type ContentType = Annotated[_TYPE, Describe(api="What form it takes.")]
type ContentStatus = Annotated[_STATUS, Describe(api="How far along it is.")]
type ContentTopic = Annotated[
    str,
    Field(json_schema_extra={"format": "textarea"}),
    Describe(api="Topic, in a few words. Empty when not recorded."),
]


def published_on(urls) -> EntityLink | None:
    """The one site every one of ``urls`` is on, as a link to the project that publishes there.

    None when nothing is published or the addresses are on more than one
    site. A site no project publishes is named without a page.
    """

    hosts = {urlsplit(web_url(url)).hostname for url in urls if url}
    hosts.discard(None)
    if len(hosts) != 1:
        return None
    (host,) = hosts
    project = projects_by_hostname().get(host)
    if project is None:
        return EntityLink(label=host, kind="service", kind_label="Site")
    return entity_link("project", project.slug, label=host)


@dataclass(frozen=True, slots=True)
class ContentCommand:
    title: ContentTitle
    slug: Annotated[str, Describe("Its address in HQ; blank derives one from the title.")] = ""
    content_type: ContentType = ContentItem.Type.ARTICLE
    status: ContentStatus = ContentItem.Status.DRAFT
    topic: Annotated[ContentTopic, Field(title="Description")] = ""
    tags: Annotated[str, Describe("Tags, separated by commas.")] = ""
    published_url: PublishedUrl = ""
    published_at: PublishedAt = None
    notes: Notes = ""
    related_projects: Annotated[
        tuple[str, ...], Names("projects"), Describe(api="The slugs of the projects it is about.")
    ] = ()
    related_assets: Annotated[
        tuple[str, ...], Names("assets"), Describe(api="The slugs of the assets it is about.")
    ] = ()
    related_expenses: Annotated[
        tuple[RecordId, ...], Names("expenses", key="id"), Describe(api="The ids of the expenses it accounts for.")
    ] = ()
    related_documentation: Annotated[
        tuple[str, ...], Names("documentation", key="doc_id"), Describe(api="The doc ids of the docs it draws on.")
    ] = ()


def serialize_content(item: ContentItem, *, relationships: bool = True) -> dict[str, Any]:
    fields = row(item, ContentRow, url=entity_link(Kind.WRITEUP, item.slug).url, tags=item.tag_list)
    if relationships:
        fields["relationships"] = {
            "projects": list(item.related_projects.order_by("slug").values_list("slug", flat=True)),
            "assets": list(item.related_assets.order_by("slug").values_list("slug", flat=True)),
            "expense_ids": list(item.related_expenses.order_by("id").values_list("id", flat=True)),
            "documentation": safe_doc_ids(item.related_documentation),
        }
    return fields


def list_content(*, limit: int = 50) -> dict[str, Any]:
    return listing(ContentItem, partial(serialize_content, relationships=False), limit=limit)


def get_content(slug: str) -> dict[str, Any]:
    """One writeup, video or page by its slug, with the records it is linked to."""

    return addressable(ContentItem, serialize_content, slug)


save_content = linked_saver(
    "content",
    serialize_content,
    refusals=Held("That writeup or page was not found.", "That writeup or page changed after it was read."),
    links={
        "related_projects": Link("slug", "A related project was not found."),
        "related_assets": Link("slug", "A related asset was not found."),
        "related_expenses": Link("id", "A related expense was not found."),
        "related_documentation": Link("doc_id", "A related documentation record was not found."),
    },
)


class ContentRow(TypedDict):
    """One writeup, video or page, published or not."""

    slug: RecordSlug
    url: PageUrl
    title: ContentTitle
    content_type: ContentType
    status: ContentStatus
    topic: ContentTopic
    tags: Annotated[list[str], Describe("The tags it is filed under, in the order they were written.")]
    published_url: PublishedUrl
    published_at: PublishedAt
    notes: Notes
    created_at: AddedAt
    updated_at: UpdatedAt
