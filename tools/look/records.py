"""The example estate's pages as its server draws them, so dev:look can name a
record's page by its route or by a template it draws, and refuse a record's
address the estate does not hold before anything is looked at.

The estate is built on the first question, in a transaction rolled back once
the names are read, and asked as dev:look's browser asks it: as production,
marked as a prefetch so a page that would act is refused. Its pages are each
navigation page and every record's page those, and the parts they fetch into
themselves, link to, read in that order and only as far as a question needs,
and past them a record's page of each route those and the pages they lead
to link to (`estate_pages.each_route`), for a template none of those draws;
a page's templates are the test client's record of what
it rendered. The component catalog's entries are drawn as its gate draws
them, once a question reaches past every page (`drawings`).
"""

from collections.abc import Iterator
from contextlib import ExitStack
from types import TracebackType
from typing import Any, Self

from hq.platform.core.tests.browser.estate_pages import (
    fragments_of,
    links_in,
    navigation,
    owner_client,
    record_address,
)
from tools.task import Drawn
lazy from hq.platform.core.example_estate import REQUEST

# Imported only once a template is looked for past the estate's links.
lazy from hq.platform.core.tests.browser.catalog.drawings import drawings


class EstatePages:
    """:class:`task.Records` over a seed's estate, built when first asked and rolled back on close."""

    def __init__(self, seed: str):
        self.seed = seed
        self._stack = ExitStack()
        self._client: Any = None
        self._linked: list[str] = []
        self._crawl = self._crawling()
        self._at: dict[str, tuple[Drawn, list[str]] | None] = {}
        self._parts: dict[tuple[object, ...], Any] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self._stack.close()

    def _ask(self, address: str, **headers: str) -> Any:
        if self._client is None:
            self._client = self._stack.enter_context(owner_client(self.seed))
        return self._client.get(address, secure=True, follow=True, HTTP_SEC_PURPOSE="prefetch", **REQUEST, **headers)

    def _draw(self, address: str) -> tuple[Drawn, list[str]] | None:
        """What the page ``address`` lands on drew, and the links it and its parts hold."""

        if address not in self._at:
            self._at[address] = None
            response = self._ask(address)
            if response.status_code == 200 and "html" in response.get("Content-Type", ""):
                landed = response.request["PATH_INFO"]
                templates = _templates(response)

                def ask(_client: Any, url: str, **headers: str) -> Any:
                    # A part is the same request from every page that fetches it (the header's), so it is asked once.
                    key = (url, *sorted(headers.items()))
                    if key not in self._parts:
                        self._parts[key] = self._ask(url, **headers)
                    part = self._parts[key]
                    templates.update(_templates(part))
                    return part

                body = response.content.decode()
                parts: dict[tuple[str, str], str] = {}
                fragments_of(self._client, landed, body, parts, ask)
                self._at[address] = (Drawn(frozenset(templates)), links_in(landed, (body, *parts.values())))
        return self._at[address]

    def at(self, address: str) -> Drawn | None:
        drawn = self._draw(address)
        return drawn[0] if drawn else None

    def entries(self) -> Iterator[tuple[str, Drawn]]:
        for name, drawing in drawings().items():
            yield name, Drawn(drawing.templates)

    def linked(self) -> Iterator[str]:
        # What an earlier question read first, then the rest as it is read.
        yield from list(self._linked)
        for address in self._crawl:
            if address not in self._linked:
                self._linked.append(address)
                yield address

    def links(self, address: str) -> list[str]:
        drawn = self._draw(address)
        return drawn[1] if drawn else []

    def _crawling(self) -> Iterator[str]:
        """Each navigation page, then each record's page it links to: a record's page is drawn only when asked."""

        for address in navigation():
            yield address
            if page := self._draw(address):
                yield from dict.fromkeys(filter(None, map(record_address, page[1])))


def _templates(response: Any) -> set[str]:
    return {template.name for template in getattr(response, "templates", ()) if template.name}
