"""A refusal as a person reads it on a page; as the whole response it is
``refusal_status.refusal_response``."""

from typing import Any

from django.contrib import messages
from django.http import HttpRequest
lazy from django.core.exceptions import ValidationError
lazy from django.forms import BaseForm

from hq.platform.application.record_errors import Refused
from hq.platform.application.refusal_status import refusal_of
lazy from hq.platform.application.input_errors import MISWRITTEN
lazy from hq.platform.application.labels import capfirst
lazy from hq.platform.application.ui import ended


def say_refused(request: HttpRequest, refused: Refused, *, form: BaseForm | None = None) -> None:
    """Say ``refused`` on the form drawn again (each field's detail beside it,
    else the sentence above) or on the next page."""

    if form is None:
        messages.error(request, refused.said)
    elif not _placed(form, refused.details):
        form.add_error(None, refused.said)


def form_refusal(name: str, form: BaseForm) -> Refused:
    """The refusal of a form for ``name`` that refused what was sent, as the command would answer it."""

    return refusal_of(ValidationError(form.errors.as_data()), name=name)


def _placed(form: BaseForm, details: Any) -> bool:
    """Put each field's problem from an ``invalid_input`` refusal's details (the list ``input_errors``
    describes, its location the field) beside it, as a sentence, the field's own for one written another way
    than its declared example; whether all were. A problem
    inside a field (one coordinate of a point) is left to the sentence, which
    names the part."""

    if not isinstance(details, list) or not details:
        return False
    placed = True
    for item in details:
        location = item.get("loc") if isinstance(item, dict) else None
        field = str(location[0]) if location and len(location) == 1 else ""
        if field in form.fields and item.get("msg"):
            own = form.fields[field].error_messages if item.get("type") == MISWRITTEN else {}
            form.add_error(field, own.get(MISWRITTEN) or ended(capfirst(item["msg"])))
        else:
            placed = False
    return placed
