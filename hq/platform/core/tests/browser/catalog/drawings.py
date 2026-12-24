"""What each page of the component catalog draws: every template its render announces."""

import functools
from typing import Any

from django.test.signals import template_rendered

lazy from hq.platform.core.tests.browser import catalog


@functools.cache
def drawings() -> dict[str, frozenset[str]]:
    """The templates of each page of the catalog as its gate draws it."""

    found = {}
    heard: set[str] = set()

    def hear(sender: Any, template: Any, **_: Any) -> None:
        if template.name:
            heard.add(template.name)

    template_rendered.connect(hear)
    try:
        for name in catalog.PAGES:
            heard.clear()
            catalog.page(name)
            found[name] = frozenset(heard)
    finally:
        template_rendered.disconnect(hear)
    return found
