"""A browser's write: the capability a form runs, sent under the retry key the form posts.

Every write form carries ``{% write_token %}``, which draws the CSRF field and
a fresh key, and ``run_posted`` and ``execute_posted`` send that key, so a form
sent twice (a double press, a resend after an answer that never arrived) acts
once, as a token's write does. A refused answer is
``hq.platform.core.web_refusals``' to say.
"""

import json
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import replace
from functools import cache
from itertools import takewhile
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAliasType, Unpack, get_type_hints

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import UploadedFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Model
from django.http import HttpRequest
from django.utils.text import get_text_list
from pydantic import ConfigDict, TypeAdapter, ValidationError
from pydantic_core import to_json
lazy from django.forms import BaseForm

from . import capabilities, passkey
from .call_envelope import Beside
from .capabilities import Ran, enveloped, first_answer, run_capability
from .command_fields import CONFIRM, for_agents
from .forms import file_as_sent
from .integration_specs import STALE_WRITE_KEYWORD, capability_schema, command_adapter
from .json_schemas import fields as whole_fields
from .refusal_codes import Code
from .security import web_principal
from .sequence_steps import INSTANCE
from .ui import ended, first_few
lazy from .record_errors import Refused
lazy from .records.commands import records_for

if TYPE_CHECKING:
    from .integration_specs import CapabilitySpec

# The hidden field the key travels in: a name no command declares, like the
# command form's other fields of its own.
RETRY_KEY_FIELD = "__retry_key"
# The hidden field a form's page names ``drawn_holding`` in.
DRAWN_FIELD = "__drawn_holding"

# What a field left blank holds: a closed object's, when every field it holds was.
_BLANK: tuple[object, ...] = (None, "", [], {})

# Between a closed object's name and each of its fields' names in the form,
# so ``parameters.cache`` is the ``cache`` the ``parameters`` object holds.
INSIDE = "."


class Child(NamedTuple):
    """One field of an object a form fills: its name, and whether it must be sent and may be null."""

    name: str
    asked: bool
    nullable: bool


def new_key() -> str:
    """A key for one drawing of a form."""

    return f"web:{secrets.token_urlsafe(24)}"


def run_posted(request: HttpRequest, name: str, payload: dict[str, Any], **beside: Unpack[Beside]) -> Ran | Refused:
    """Run ``name`` as the signed-in person, under the key their form posted,
    with what the form sent as text read in the command's types
    (``_as_documented``), as a press of the workflow instance its address
    names (``SequenceSpec.press_url``), a form's link or a control's route.
    A delete's ``Confirm`` is the record its page named. One that needs a
    passkey is kept and asked for it (``passkey.PressWaits``)."""

    spec = capabilities.capability_spec(name)
    named: Beside = {"instance": request.GET.get(INSTANCE), **beside}
    if spec is not None and CONFIRM in for_agents(spec.command_type):
        payload = {**payload, CONFIRM: str(beside.get("target"))}
    sent = payload if spec is None else _as_documented(spec.command_type, payload)
    ran = run_capability(
        name,
        sent,
        principal=replace(web_principal(request.user), passkey_at=passkey.proof(request)),
        idempotency_key=_call_key(request),
        **named,
    )
    if isinstance(ran, Refused) and ran.code == Code.INSUFFICIENT_USER_AUTHENTICATION:
        raise passkey.PressWaits(name, sent, beside.get("target"))
    return ran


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


def said(request: HttpRequest, *answers: dict[str, Any]) -> None:
    """Put what a press that ran says (each answer's ``message``) on the next page, as one toast."""

    if message := in_one([str(answer.get("message") or "") for answer in answers]):
        messages.success(request, message)


def in_one(sentences: Iterable[str]) -> str:
    """``sentences`` as one: those that differ only in what they name say it
    once, naming each ("HQ now manages a, b and c."), and any others follow one another."""

    each = list(dict.fromkeys(filter(None, sentences)))
    if len(each) < 2:
        return "".join(each)
    words = [sentence.removesuffix(".").split(" ") for sentence in each]
    lead = _shared(words)
    names = [said[lead:] for said in words]
    tail = _shared([said[::-1] for said in names])
    named = [" ".join(said[: len(said) - tail]) for said in names]
    if not lead or any(not name or ". " in name for name in named):
        return " ".join(each)
    listed = get_text_list(first_few(named, _NAMED), "and")
    return ended(" ".join((*words[0][:lead], listed, *names[0][len(names[0]) - tail :])))


def _shared(sentences: list[list[str]]) -> int:
    """How many words every one of ``sentences`` begins with alike."""

    return sum(1 for _ in takewhile(lambda each: len(set(each)) == 1, zip(*sentences, strict=False)))


# How many things one toast names before it counts the rest.
_NAMED = 6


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


def _beside(name: str) -> bool:
    """Whether a form's field ``name`` is the call's or the page's, never the command's."""

    return name.startswith("__") or name in {"next", STALE_WRITE_KEYWORD}


def drawn_holding(form: BaseForm) -> tuple[str, ...]:
    """The fields ``form`` may be sent without that it was drawn holding a value in.

    Its page posts them back (``DRAWN_FIELD``), so a form drawn again after a
    refusal says what the first drawing held. A file is left out, since its
    control sends nothing for the file kept, and so is a value never drawn
    back, a key.
    """

    if form.is_bound:
        return tuple(str(form.data.get(DRAWN_FIELD) or "").split())
    return tuple(
        bound.name
        for bound in form
        if not (bound.field.required or bound.field.widget.needs_multipart_form or _beside(bound.name))
        and (value := bound.value()) not in _BLANK
        and bound.field.widget.format_value(value) is not None
    )


def form_payload(form: BaseForm, spec: CapabilitySpec, *, pressed: bool = False) -> dict[str, Any]:
    """A valid form's values as ``spec``'s payload, the JSON every door sends.

    A record a field chose is sent by its key, the field its domain names it
    by, and a file picked as ``file_as_sent`` makes it. A field left blank
    clears what the form was drawn holding (``drawn_holding``), as null where
    the command takes one. One drawn blank, or that the post does not say held
    a value, is left out, as a caller leaves it out: it takes its default, or
    an update keeps it. So is one the command cannot hold empty (an amount). A
    form ``pressed`` posts only what its control sends, so a field that leaves
    out is no blank, and one it names as blank is sent as blank, as its page
    showed it.

    A field the command does not take is left out when it holds what the form
    was drawn with, and refused when it changed, since its value would be lost.
    """

    schema = capability_schema(spec)
    takes, required = whole_fields(schema), schema.get("required", ())
    held = drawn_holding(form)
    lost = [
        name
        for name in form.changed_data
        if name in form.cleaned_data and name.partition(INSIDE)[0] not in takes and not _beside(name)
    ]
    if lost:
        raise ImproperlyConfigured(f"{spec.name} takes no {', '.join(lost)}, which {type(form).__name__} sends.")
    posted = {name.partition(INSIDE)[0] for name in (*form.data, *held)}
    # A value the form makes from controls of its own (a week from a choice a
    # day) held one where any of those did.
    made = any(name.partition(INSIDE)[0] not in takes for name in held)
    # Each closed object the form draws as its own fields (``CapabilityCommandForm.nested``).
    nested: Mapping[str, tuple[Child, ...]] = getattr(form, "nested", {})

    def filled(within: str, children: Iterable[Child]) -> dict[str, Any]:
        found = {}
        for name, asked, nullable in children:
            path = f"{within}{name}"
            value = filled(f"{path}{INSIDE}", nested[path]) if path in nested else _as_sent(form.cleaned_data.get(path))
            if value in _BLANK and not (asked or pressed or (path in held if path in form.fields else made)):
                continue
            if value == "" and nullable and not pressed:
                value = None
            if value is not None or nullable:
                found[name] = value
        return found

    drawn = (
        Child(name, name in required, takes_null(field))
        for name, field in takes.items()
        if (name in form.cleaned_data or name in nested) and (name in posted or not pressed)
    )
    return json.loads(json.dumps(filled("", drawn), cls=DjangoJSONEncoder))


def takes_null(field: dict[str, Any]) -> bool:
    """Whether a field of this schema may be null."""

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
