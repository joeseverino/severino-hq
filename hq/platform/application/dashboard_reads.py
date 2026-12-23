"""HQ at a glance as a machine reads it: what needs doing, from the operating
snapshot without the parts only its page reads.

It keeps the figures, the cards and a page of the queue, and names the
resource that reads each other list.
"""

from typing import Annotated, Any, TypedDict

from pydantic import Field

from .dashboard import operating_snapshot
from .findings.told import ACTION_ITEM
from .projection import MAX_PAGE_SIZE, page_of
from .resources import PageNumber, ResourceQuery, readable, resource_registry
from .security import Principal
lazy from .plugins import carried

# The queue's first page as a machine is answered it: every domain, an
# extension's too, raises items into the queue, so the glance and MCP's
# list_resource answer the most urgent few, and next the rest.
ACTION_ITEMS_PAGE = 4

# The glance's own page of the queue, smaller than every list's default.
type GlanceLimit = Annotated[
    int,
    Field(
        ge=1,
        le=MAX_PAGE_SIZE,
        description=f"How many queue items a page holds, 1 to {MAX_PAGE_SIZE}, most urgent first; `page` reads the "
        "ones after.",
    ),
]


class GlanceQuery(ResourceQuery):
    """A page of the queue, the most urgent first, beside the figures."""

    limit: GlanceLimit = ACTION_ITEMS_PAGE
    page: PageNumber = 1


class OtherList(TypedDict):
    """A list the glance leaves to its resource's read: list ``resource`` with ``filters``."""

    resource: str
    filters: dict[str, Any]


# The page's lists another read answers, each by the resource whose list it is.
_LISTED: dict[str, tuple[str, dict[str, Any]]] = {
    "recent_activity": ("audit", {"events": True}),
    "active_projects": ("projects", {"status": "active"}),
    "draft_content": ("content", {"status": "draft"}),
    "recent_published": ("content", {"status": "published"}),
}


def _lists(principal: Principal) -> dict[str, OtherList]:
    registry = resource_registry()
    return {
        part: {"resource": name, "filters": filters}
        for part, (name, filters) in _LISTED.items()
        if readable(registry[name], principal)
    }


def read_dashboard(*, limit: int, principal: Principal) -> dict[str, Any]:
    """The ``dashboard`` resource: a page of the queue, most urgent first, its
    ``total`` counting the whole queue, beside the figures and cards, each part
    the caller may not read (``unread``), and the resource that reads each of
    the page's other lists (``lists``), one the caller may not read left out."""

    snapshot = operating_snapshot(principal=principal)
    return {
        **page_of(snapshot["priority"], limit, each=ACTION_ITEM.of),
        "generated_at": snapshot["generated_at"],
        "upstreams": snapshot["upstreams"],
        "year": snapshot["year"],
        "kpis": snapshot["kpis"],
        "cards": [carried(card) for card in snapshot["cards"]],
        "unread": snapshot["unread"],
        "lists": _lists(principal),
    }
