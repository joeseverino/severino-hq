"""A browser's write: the capability a form runs, sent under the retry key the form posts.

Every write form carries ``{% write_token %}``, which draws the CSRF field and
a fresh key, and ``run_posted`` and ``execute_posted`` send that key, so a form
sent twice (a double press, a resend after an answer that never arrived) acts
once, as a token's write does. A refused answer is
``hq.platform.core.web_refusals``' to say.
"""

import json
import secrets
from collections.abc import Iterable
from dataclasses import fields
from functools import cache
from typing import Any, TypeAliasType, get_type_hints

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import UploadedFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Model
from django.http import HttpRequest
from pydantic import ConfigDict, TypeAdapter, ValidationError
from pydantic_core import to_json
lazy from django.forms import BaseForm

from . import capabilities
from .capabilities import Ran, enveloped, first_answer, run_capability
from .forms import file_as_sent
from .integration_specs import command_adapter, command_schema
from .json_schemas import fields as whole_fields
from .security import web_principal
from .sequence_steps import INSTANCE
lazy from .record_errors import Refused
lazy from .records.commands import records_for

# The hidden field the key travels in: a name no command declares, like the
# command form's other fields of its own.
RETRY_KEY_FIELD = "__retry_key"


def new_key() -> str:
    """A key for one drawing of a form."""

    return f"web:{secrets.token_urlsafe(24)}"


def run_posted(
    request: HttpRequest,
    name: str,
    payload: dict[str, Any],
    *,
    target: str | int | None = None,
    expected_updated_at: str | None = None,
) -> Ran | Refused:
    """Run ``name`` as the signed-in person, under the key their form posted,
    with what the form sent as text read in the command's types
    (``_as_documented``), as a press of the workflow instance its address
    names (``SequenceSpec.press_url``), a form's link or a control's route."""

    spec = capabilities.capability_spec(name)
    return run_capability(
        name,
        payload if spec is None else _as_documented(spec.command_type, payload),
        principal=web_principal(request.user),
        target=target,
        expected_updated_at=expected_updated_at,
        idempotency_key=_call_key(request),
        instance=request.GET.get(INSTANCE),
    )


def _as_documented(command_type: type, payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` with each field the command's strict read refuses read as a form's text.

    A form posts text: a weekday's checkbox sends ``"0"`` where the document
    says an integer. Each such field is read leniently and sent as its JSON, so
    what the call holds for approval and records is what an agent would send.
    A field even that cannot read stays as sent, for the call's refusal to name.
    """

    try:
        command_adapter(command_type).validate_json(to_json(payload), strict=True)
    except ValidationError as refused:
        wrong = {error["loc"][0] for error in refused.errors() if error["loc"]}
    else:
        return payload
    return {
        name: _read_as_typed(command_type, name, value) if name in wrong else value for name, value in payload.items()
    }


def _read_as_typed(command_type: type, name: str, value: Any) -> Any:
    adapter = _field_adapter(command_type, name)
    if adapter is None:
        return value
    try:
        return adapter.dump_python(adapter.validate_python(value), mode="json")
    except ValidationError:
        return value


@cache
def _field_adapter(command_type: type, name: str) -> TypeAdapter[Any] | None:
    hint = get_type_hints(command_type, include_extras=True).get(name)
    if hint is None:
        return None
    # Closed as the command's own validator is (``command_adapter``), so a
    # field it would refuse is never read into one it takes.
    alias: Any = TypeAliasType(f"{command_type.__name__}_{name}", hint)
    return TypeAdapter(alias, config=ConfigDict(extra="forbid"))


def execute_posted(
    request: HttpRequest,
    name: str,
    payload: dict[str, Any],
    *,
    target: str | int | None = None,
    expected_updated_at: str | None = None,
) -> dict[str, Any]:
    """``run_posted`` as ``hq_sdk`` publishes it (``enveloped``), its ``message`` said on the next page (``said``)."""

    ran = run_posted(request, name, payload, target=target, expected_updated_at=expected_updated_at)
    if not isinstance(ran, Refused):
        said(request, ran.answer)
    return enveloped(ran)


def scripted(request: HttpRequest) -> bool:
    """Whether a page's script sent the request, rather than a person opening a
    page or sending a plain form: by the browser's own word for it
    (Sec-Fetch-Mode, Fetch Metadata Request Headers 2.2), since a live stream
    can carry no header of HQ's. A browser gives that word over HTTPS alone, so
    without it ``hqFetch``'s own header says so."""

    if mode := request.headers.get("Sec-Fetch-Mode"):
        return mode != "navigate"
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def said(request: HttpRequest, answer: dict[str, Any]) -> None:
    """Put what a write that ran says (its answer's ``message``) on the next page."""

    if message := str(answer.get("message") or ""):
        messages.success(request, message)


def _call_key(request: HttpRequest) -> str | None:
    """The key for this request's next capability call, or None when the form posted none.

    One post may run several capabilities, and a key names one request, so the
    first call takes the posted key and each later one the key with its place
    appended. A resend runs the same calls in the same order, so each meets its
    own first answer.
    """

    sent = request.POST.get(RETRY_KEY_FIELD) or None
    if sent is None:
        return None
    calls = request.__dict__.get("_retry_key_calls", 0) + 1
    request.__dict__["_retry_key_calls"] = calls
    return sent if calls == 1 else f"{sent}.{calls}"


def posted_answer(request: HttpRequest) -> dict[str, Any] | None:
    """What this same post was answered the first time it wrote, or None.

    Read before the form is validated again: what the first post wrote can
    make its own resend invalid (a slug now taken, a record now gone). An
    answer found stands for the post's first call, so each call the view makes
    after it takes the key it took the first time.
    """

    sent = request.POST.get(RETRY_KEY_FIELD) or None
    if sent is None:
        return None
    answer = first_answer(web_principal(request.user), sent)
    if answer is not None:
        _call_key(request)
    return answer


def form_payload(form: BaseForm, command: type) -> dict[str, Any]:
    """A valid form's values as ``command``'s payload, the JSON every door sends.

    A record a field chose is sent by its key, the field its domain names it
    by, and a file picked as ``file_as_sent`` makes it. A field the command
    does not take is left out when it holds what the form was drawn with (a
    stored file not replaced), and refused when it changed, since its value
    would be lost.
    """

    takes = {field.name for field in fields(command)}
    lost = [name for name in form.changed_data if name in form.cleaned_data and name not in takes]
    if lost:
        raise ImproperlyConfigured(f"{command.__name__} takes no {', '.join(lost)}, which {type(form).__name__} sends.")
    # A field left blank that the command cannot hold empty (an amount) is
    # left out, as a caller leaves it out: it takes its default, or an update keeps it.
    nullable = {name for name, field in whole_fields(command_schema(command)).items() if _takes_null(field)}
    sent = {
        name: _as_sent(value)
        for name, value in form.cleaned_data.items()
        if name in takes and (value is not None or name in nullable)
    }
    return json.loads(json.dumps(sent, cls=DjangoJSONEncoder))


def _takes_null(field: dict[str, Any]) -> bool:
    arms = field.get("anyOf", [field])
    return any(arm.get("type") == "null" or not {"type", "$ref", "enum"} & arm.keys() for arm in arms)


def _as_sent(value: Any) -> Any:
    if isinstance(value, Model):
        return _key(value)
    if isinstance(value, UploadedFile):
        return file_as_sent(value)
    if isinstance(value, Iterable) and not isinstance(value, str | bytes | dict):
        return [_as_sent(item) for item in value]
    return value


def _key(record: Model) -> Any:
    """What a command names ``record`` by: its domain's lookup, or its primary key."""

    try:
        lookup = records_for(type(record)).lookup
    except LookupError:
        return record.pk
    return getattr(record, lookup)
