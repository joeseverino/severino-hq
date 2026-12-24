"""A refused answer as a person reads it on a page; as the whole response it is
``refusal_status.refusal_response``."""

from typing import Any

from django.contrib import messages
from django.http import HttpRequest
lazy from django.core.exceptions import ValidationError
lazy from django.forms import BaseForm

from hq.platform.application.refusal_status import Refusal, refusal_of
lazy from hq.platform.application.input_errors import django_refusal
lazy from hq.platform.application.labels import capfirst
lazy from hq.platform.application.refusal_codes import Code
lazy from hq.platform.application.refusal_status import refuse
lazy from hq.platform.application.ui import ended


def refused(request: HttpRequest, answer: dict[str, Any], *, form: BaseForm | None = None) -> Refusal | None:
    """The refusal ``answer`` carries, or None when it ran, said on the form drawn again
    (each field's detail beside it, else the sentence above) or on the next page.
    Its ``status`` is the one the view answers with."""

    if answer.get("ok"):
        return None
    refusal = refusal_of(answer)
    if form is None:
        messages.error(request, refusal.message)
    elif not _placed(form, refusal.details):
        form.add_error(None, refusal.message)
    return refusal


def form_refusal(name: str, form: BaseForm) -> dict[str, Any]:
    """The refusal of a form for ``name`` that refused what was sent, as the command would answer it."""

    asked = django_refusal(name, ValidationError(form.errors.as_data()))
    return refuse(Code.INVALID_INPUT, asked.message, asked.details)


def _placed(form: BaseForm, details: Any) -> bool:
    """Put each field's problem from an ``invalid_input`` refusal's details (the list ``input_errors``
    describes, its location the field) beside it, as a sentence; whether all were. A problem
    inside a field (one coordinate of a point) is left to the sentence, which
    names the part."""

    if not isinstance(details, list) or not details:
        return False
    placed = True
    for item in details:
        location = item.get("loc") if isinstance(item, dict) else None
        field = str(location[0]) if location and len(location) == 1 else ""
        if field in form.fields and item.get("msg"):
            form.add_error(field, ended(capfirst(item["msg"])))
        else:
            placed = False
    return placed
