"""A page of a list, which a list with keys of its own extends."""

from typing import Annotated, Any, TypedDict

from ..describe import Describe


class PagePosition(TypedDict):
    """Where a page of a list stands among the others."""

    total: Annotated[
        int | None, Describe("How many records matched in all, where the list counts them cheaply; else null.")
    ]
    truncated: Annotated[
        bool, Describe("Whether more records follow this page; `next` reads the page after, and is null on the last.")
    ]
    next: Annotated[int | None, Describe("The `page` after this one; null on the last.")]
    previous: Annotated[int | None, Describe("The `page` before this one; null on the first.")]


class ResourceCollection(PagePosition):
    """One page of a list: every list holds these, and one with keys of its own names each in the page type it answers."""

    items: Annotated[
        list[dict[str, Any]],
        Describe(
            "The page's records, in the list's order, each of its list's item type; one the caller may not see is left out."
        ),
    ]
    count: Annotated[int, Describe("How many records this page holds.")]
