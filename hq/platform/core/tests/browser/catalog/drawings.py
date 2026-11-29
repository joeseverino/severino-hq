"""What each page of the component catalog draws: every template its render
announces, and the classes and data attributes of its markup."""

import functools
import re
from dataclasses import dataclass
from typing import Any

from django.test.signals import template_rendered

lazy from hq.platform.core.tests.browser import catalog

# The words of a page's markup a selector can name: each class, and each data attribute.
_CLASSES = re.compile(r"""\sclass\s*=\s*["']([^"']*)["']""")
_DATA = re.compile(r"\s(data-[\w-]+)")


@dataclass(frozen=True, slots=True)
class Drawing:
    """What an entry's page drew: every template, and the words of its markup."""

    templates: frozenset[str]
    words: frozenset[str]


@functools.cache
def drawings() -> dict[str, Drawing]:
    """Each page of the catalog as its gate draws it. The gallery holds every
    part in a shadow root of its own, which no probe reads, so it is none of
    these."""

    found = {}
    heard: set[str] = set()

    def hear(sender: Any, template: Any, **_: Any) -> None:
        if template.name:
            heard.add(template.name)

    template_rendered.connect(hear)
    try:
        for name in catalog.PAGES:
            if name == catalog.GALLERY:
                continue
            heard.clear()
            markup = catalog.page(name)
            words = {word for value in _CLASSES.findall(markup) for word in value.split()}
            found[name] = Drawing(frozenset(heard), frozenset(words.union(_DATA.findall(markup))))
    finally:
        template_rendered.disconnect(hear)
    return found
