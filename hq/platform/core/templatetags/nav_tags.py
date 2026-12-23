"""Links that carry a query, and one value out of a mapping by a key the template holds."""

from typing import Annotated, Any

from django import template

from hq.platform.application.describe import Describe
from hq.platform.application.url_query import with_query
from hq.platform.core.template_parts import Part, Purpose, slotted

register = template.Library()


def query_added(
    url: Annotated[str, Describe("The address, which may hold a query of its own.")],
    **query: Annotated[Any, Describe("Each name=value added to it.")],
) -> str:
    """``url`` with each ``name=value`` given added to its own query, encoded."""

    return with_query(url, query)


# A tag rather than a filter: a filter takes one argument, and an address
# asks for one value or several, read from the page, which the tag encodes.
slotted(
    Part(
        purpose=Purpose.VALUES,
        name="with_query",
        about=(
            "An address with a query added to its own, each value encoded: written where it stands, or kept "
            "with `as` for the part that links it."
        ),
        function=query_added,
        example='{% with_query "/example/" kind="host" as hosts_url %}{% button "Hosts" hosts_url %}',
    ),
    library=register,
)
