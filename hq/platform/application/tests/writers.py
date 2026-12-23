"""Forms and retry keys posted by tests of web writes."""

import secrets
from typing import Any

from django.http import HttpResponse

from hq.platform.application.markup_testing import all_elements

from ..web_writes import RETRY_KEY_FIELD


def keyed(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """``payload`` with a fresh retry key, as a token's change carries one, for a
    test whose subject is not the key (``run_capability`` refuses one without)."""

    return {**(payload or {}), "idempotency_key": f"example-{secrets.token_hex(8)}"}


def runbook(doc_id: str) -> dict[str, str]:
    """A manifest entry the importer takes, for a test whose subject is not the
    entry (a documentation sync's schema refuses one missing a field)."""

    return {
        "doc_id": doc_id,
        "title": "Example",
        "doc_type": "runbook",
        "status": "active",
        "system": "Example service",
        "environment": "other",
        "sensitivity": "internal",
    }


def drawn_key(response: HttpResponse, attribute: str, value: str | None = None) -> str:
    """The retry key the page drew in its one write form carrying ``attribute``
    (equal to ``value`` when given), as a browser posts it."""

    (key,) = (
        field.attrs["value"]
        for field in all_elements(response)
        if field.tag == "input"
        and field.attrs.get("name") == RETRY_KEY_FIELD
        and any(
            form.tag == "form" and attribute in form.attrs and value in (None, form.attrs[attribute])
            for form in field.ancestors
        )
    )
    return key
