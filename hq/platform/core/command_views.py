"""Human execution adapter for the canonical capability registry."""

import json
import secrets
from typing import TYPE_CHECKING, Any, override

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views import View

from hq.platform.application.absence import DoesNotApply
from hq.platform.application.capabilities import capability_spec
from hq.platform.application.command_forms import command_form_class, own_fields
from hq.platform.application.command_routes import RouteNamed, command_url
from hq.platform.application.command_targets import (
    capability_target_initial,
    capability_target_options,
    page_named,
    record_options,
    starting_page,
    target_page,
    with_requested_target,
)
from hq.platform.application.contracts import route_url
from hq.platform.application.domains import all_domains
from hq.platform.application.integration_specs import (
    ON_ITS_PAGE,
    answer_type,
    capability_schema,
    requested,
)
from hq.platform.application.integrations import held_graph
from hq.platform.application.json_schemas import LOCAL, fields, json_schema
from hq.platform.application.labels import field_label, lower_first
from hq.platform.application.linked import Linked
from hq.platform.application.pages import page_context
from hq.platform.application.payload_words import value_words
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import refusal_of, refusal_response, refuse
from hq.platform.application.resource_operations import OperationAsked
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next, web_principal
from hq.platform.application.service_context import Cell, ServiceSection
from hq.platform.application.tables import Fact, Field
from hq.platform.application.web_writes import run_posted, said, scripted
from hq.platform.core.web_refusals import form_refusal, refused
lazy from hq.platform.application.automation_verdict import run_again
lazy from hq.platform.application.instances import opened, started, taken_by
lazy from hq.platform.application.sequence_steps import INSTANCE

if TYPE_CHECKING:
    from hq.platform.application.integration_specs import CapabilitySpec


def _json_value(value):
    """Normalize native form values to the same JSON contract as API/MCP."""

    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


_SCALAR = (str, int, float, bool, type(None))


def _cell(value) -> str:
    return DoesNotApply().words if value is None else value_words(value)


def _result_projection(
    payload: dict, said: dict[str, dict[str, Any]], definitions: dict[str, Any]
) -> tuple[tuple[Fact, ...], ServiceSection | None]:
    """The facts a result states, and the one list it carries, if any.

    A result is a machine contract that a person reads as facts: its scalars
    become a definition list and its one list of flat records a table, the JSON
    kept behind a disclosure. Each is labeled as a form labels its field, from
    what the command's answer type declares of it (``said``), and a shape that
    does not fit shows the JSON alone.
    """

    facts = tuple(
        Fact(_label(key, said), _cell(value))
        for key, value in payload.items()
        if key != "ok" and isinstance(value, _SCALAR)
    )
    listed = next(((key, value) for key, value in payload.items() if _is_flat_records(value)), None)
    return facts, _result_table(*listed, said, definitions) if listed else None


def _label(key: str, said: dict[str, dict[str, Any]]) -> str:
    return field_label(key, said.get(key, {}).get("title"))


def _answer_fields(schema: dict[str, Any], definitions: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each field an answer's schema declares, whole, by name, across every
    shape the answer may take."""

    found: dict[str, dict[str, Any]] = {}
    for arm in schema.get("anyOf") or (schema,):
        whole = definitions.get(arm.get("$ref", "").removeprefix(LOCAL), arm)
        for name, field in fields({**whole, "$defs": definitions}).items():
            found.setdefault(name, field)
    return found


def _answer_said(spec) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """What ``spec``'s answer type declares of each of its fields, and the
    definitions they refer to; nothing for a handler that names no shape."""

    answer = answer_type(spec)
    if answer is None:
        return {}, {}
    schema = json_schema(answer, mode="serialization")
    definitions = schema.get("$defs", {})
    return _answer_fields(schema, definitions), definitions


# The kind of column a field's schema makes it: a count is a figure, and a
# value from a fixed set, a yes or no, or a moment is a state.
def _column_kind(field: dict[str, Any]) -> str:
    if field.get("type") in {"integer", "number"}:
        return "numeric"
    if field.get("type") == "boolean" or "enum" in field or "const" in field or "format" in field:
        return "status"
    return "identifier" if field.get("type") == "string" else ""


# What a command that queues work answers: how it stands and whether this
# call queued it, which the work's own page says as its state.
_QUEUED_WORK = OperationAsked.__required_keys__ | OperationAsked.__optional_keys__


def _started(payload: dict) -> str:
    """The page of the work a result says was queued (``instances.started``), "" for any other result."""

    return started(payload) if set(payload) <= _QUEUED_WORK else ""


def _is_flat_records(value: object) -> bool:
    """Whether a value is a list of records, each a non-empty mapping of scalars."""

    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(item, dict) and item and all(isinstance(field, _SCALAR) for field in item.values())
            for item in value
        )
    )


def _result_table(
    key: str, records: list[dict], said: dict[str, dict[str, Any]], definitions: dict[str, Any]
) -> ServiceSection:
    """A list of records as a table: a column for every field any record has,
    each headed and kinded as the answer type declares it, drawn as every
    registry-driven table is (partials/_page_sections.html)."""

    names = tuple(dict.fromkeys(column for item in records for column in item))
    items = said.get(key, {}).get("items", {})
    within = _answer_fields(items, definitions) if items else {}
    return ServiceSection(
        id="command-result-list",
        label=_label(key, said),
        columns=tuple(
            Field(
                _label(name, within),
                kind=_column_kind(within.get(name, {})),
                title=within.get(name, {}).get("description", ""),
            )
            for name in names
        ),
        records=tuple(tuple(Cell(_cell(item.get(column))) for column in names) for item in records),
    )


def _named_records(form, query) -> dict[str, Any]:
    """The records a link names for each field that chooses records (a run's
    machines), kept only where the field offers them, so a link cannot
    choose one its reader could not have picked. A form's own fields
    (``__target``, its confirmation) and any other field are never filled
    from a link."""

    named: dict[str, Any] = {}
    for name, field in form.fields.items():
        if name.startswith("__") or not isinstance(field, forms.TypedChoiceField | forms.TypedMultipleChoiceField):
            continue
        offered = [value for value in query.getlist(name) if value and field.valid_value(value)]
        if offered:
            named[name] = offered if isinstance(field, forms.TypedMultipleChoiceField) else offered[0]
    return named


def _declaring_page(name: str) -> str:
    """The route of the first nav item of the domain that declares the
    command ``name``, so its form's trail says what the navigation says;
    empty when no domain with a page declares it."""

    for domain in all_domains():
        provider = domain.integration.capabilities
        if domain.navigation and provider and any(spec.name == name for spec in provider()):
            return domain.navigation[0].route
    return ""


def _asked(form, posted) -> dict[str, Any]:
    """What each of a sent form's fields held, as its initial value."""

    held = {name: posted.getlist(name) for name in form.fields if name in posted}
    return {
        name: values[0] if len(values) == 1 and not isinstance(form.fields[name], forms.MultipleChoiceField) else values
        for name, values in held.items()
    }


def commands(_request):
    """Every command, where search lists them with nothing asked."""

    return redirect(f"{reverse('search')}#commands")


class PressRefused(Http404):
    """A workflow's press opened without the instance it belongs to, or from a
    link whose instance no longer offers it, said in ``sentence``."""

    def __init__(self, sentence: str) -> None:
        super().__init__(sentence)
        self.sentence = sentence


def _unplaced(spec, step: str) -> str:
    """What a workflow's press opened from no step of its says to do."""

    return f"{spec.label} is pressed from its {lower_first(step)} step. Start from Needs you."


class CommandView(View):
    """Render and execute any permitted capability without reimplementing it."""

    template_name = "command.html"
    runs = RouteNamed()
    # The command its route names, set as it dispatches.
    spec: CapabilitySpec

    @override
    def dispatch(self, request, name: str, *args, **kwargs):
        if (spec := capability_spec(name)) is None:
            raise Http404("Unknown command.")
        self.spec = spec
        self.principal = web_principal(request.user)
        try:
            self.spec.authorize(self.principal)
        except Exception as exc:
            raise PermissionDenied(refusal_of(exc, name=self.spec.name, principal=self.principal).said) from exc
        self.target_options = capability_target_options(self.spec, principal=self.principal)
        if self.target_options is not None:
            self.target_options = with_requested_target(
                self.spec,
                self.target_options,
                request.GET.get("target") or request.POST.get("__target", ""),
                principal=self.principal,
            )
        self.form_class = command_form_class(
            self.spec,
            target_options=self.target_options,
            record_choices=record_options(capability_schema(self.spec), principal=self.principal),
        )
        try:
            return super().dispatch(request, name, *args, **kwargs)
        except PressRefused as refused_press:
            if scripted(request):
                return refusal_response(refuse(Code.CONFLICT, refused_press.sentence))
            return TemplateResponse(
                request,
                self.template_name,
                {**page_context(self.spec.title), "press_refused": refused_press.sentence},
                status=409,
            )

    def _result(self):
        saved = self.request.session.get("command_center_result")
        token = self.request.GET.get("result", "")
        if not saved or not token or saved.get("token") != token:
            return None
        if saved.get("command") != self.spec.name:
            return None
        return saved

    def _context(self, form, *, result=None):
        resource = held_graph().resources.get(self.spec.subject_resource or "")
        schema = capability_schema(self.spec)
        facts, table = _result_projection(result["payload"], *_answer_said(self.spec)) if result else ((), None)
        resource_url = route_url(resource.web_route) if resource else ""
        trail = self._trail()
        start = starting_page(self.spec)
        chosen, switch = self._chosen_target(form), self._switch(form)
        return {
            # The summary under the title, as search shows it beside the command.
            **page_context(self.spec.title, self.spec.summary, trail=trail),
            "command": self.spec,
            "chosen_target": chosen,
            # What the page was opened for and where a switch stands, facts the form names.
            "stands": tuple(each for each in (chosen, switch and Fact(self.spec.title, switch["state"])) if each),
            "form": form,
            "result": result,
            "result_facts": facts,
            # The one list it carries, as the sections partials/_page_sections.html draws.
            "result_sections": (table,) if table else (),
            "result_json": (json.dumps(result["payload"], indent=2, sort_keys=True) if result else ""),
            # The JSON opens only when the result shows nothing else.
            "result_json_open": not facts and table is None,
            "return_url": safe_next(self.request),
            # Cancel goes back where it was opened from, else to the trail's end.
            "cancel_url": safe_next(self.request, fallback=trail[-1][1]),
            "resource_url": resource_url,
            "resource_label": resource.label if resource else "",
            "resource_open": f"Open {resource.label}" if resource else "",
            "hydrates_target": bool(self.spec.target_initial_fields),
            "switch": switch,
            # A command that needs what one page hands it says to start there.
            "starting_page": start,
            "start_open": f"Open {start[0]}" if start else "",
            "starts_on_its_page": self.spec.reached_from == ON_ITS_PAGE,
            "saves_blanks": self._saves_blanks(schema),
            # What the command says of itself beside its form, if it says anything.
            "about": self.spec.about(web_principal(self.request.user)) if self.spec.about is not None else None,
        }

    def _trail(self):
        """Where the form lives: the records it writes, the page it declares
        as its home, the page of the domain that declares it, or Search for a
        command that has none of them."""

        resource = held_graph().resources.get(self.spec.subject_resource or "")
        if resource and (url := route_url(resource.web_route)):
            return ((resource.label, url),)
        if home := self.spec.home or _declaring_page(self.spec.name):
            return (page_named(home),)
        return (("Search", reverse("search")),)

    def _saves_blanks(self, schema: dict) -> bool:
        """Whether a field left blank here overwrites what the record holds.

        The form leaves a blank field out, so a command on a record that may
        be sent without it saves its default. One that keeps what it is not
        sent (``Kept``), a form that opens holding the record's values, or a
        command whose every field is asked for, blanks nothing.
        """

        if not self.spec.target or self.spec.target_initial_fields or self.spec.keeps:
            return False
        return bool(own_fields(schema) - set(schema.get("required", ())))

    def _switch(self, form):
        """A command that sets one thing to yes or no, as its two buttons.

        On a page opened for one record whose value the form holds, or for a
        command that declares its ``state``, it says that value and offers
        only the button that changes it.
        """

        field = form.switch
        if not field:
            return None
        # Present where a chosen record was read into the form, else read
        # from the command's own declaration of where it stands.
        held = form.initial.get(field)
        if held is None and self.spec.state is not None:
            if not self.spec.target:
                held = self.spec.state()
            elif target := form["__target"].value():
                held = self.spec.state(str(target))
        state = None if held is None else bool(held)
        choices = tuple(
            ("true" if value else "false", self.spec.words(variant))
            for variant, value in (("on", True), ("off", False))
            if state is not value
        )
        return {
            "field": field,
            "state": "" if state is None else ("On" if state else "Off"),
            "choices": choices,
        }

    def _chosen_target(self, form):
        """The one this page was opened for, named instead of offered in a list.

        A link from a card or a record carries its target, and a list of every
        other choice beside it is noise. Only a target the list holds counts,
        so a link cannot name one the reader could not have picked.
        """

        asked = self.request.GET.get("target", "") if self.spec.target else ""
        chosen = next((option for option in self.target_options or () if option.value == asked), None)
        if chosen is None or form["__target"].value() != asked:
            return None
        field = form.fields["__target"]
        # Still the same control, so it posts as it would shown: only out of sight.
        field.widget.attrs["hidden"] = True
        # A workflow's press is for the one instance its link names.
        change = None if taken_by(self.spec.name) else Linked("Change", command_url(self.spec.name))
        return Fact(field.label, chosen.label, change)

    def get(self, request, name: str):
        initial = {"next": safe_next(request)}
        target = request.GET.get("target", "") if self.spec.target else ""
        known_targets = {option.value for option in self.target_options or ()}
        if target and (self.target_options is None or target in known_targets):
            initial["__target"] = target
            initial.update(capability_target_initial(self.spec, target, principal=self.principal))
        start = self._opened()
        named = start or _named_records(self.form_class(initial=initial), request.GET)
        result = self._result()
        # A read's form holds what it was just asked, so the next question
        # starts from the last.
        asked = result.get("asked", {}) if result else {}
        form = self.form_class(initial={**initial, **named, **asked})
        context = self._context(form, result=result)
        # A link that named a target the form cannot offer says so, rather than
        # opening on an empty choice that looks like the link worked.
        context["unoffered_target"] = target if target and "__target" not in initial else ""
        return TemplateResponse(request, self.template_name, context)

    def _opened(self):
        """What the form opens holding from the link that opened it: the run
        it asks again, or what the workflow instance it names knows of its
        press. A workflow's press opened from no step of its is refused."""

        if again := self.request.GET.get("again", ""):
            return run_again(self.spec.name, again) or None
        if not (instance := self.request.GET.get(INSTANCE, "")):
            if (way := taken_by(self.spec.name)) is not None:
                step = next(step for step in way.steps if step.takes == self.spec.name)
                raise PressRefused(_unplaced(self.spec, step.title))
            return None
        try:
            return opened(instance, self.spec.name, self.principal)
        except HostRefusal as refusal:
            raise PressRefused(str(refusal)) from refusal

    def _held(self, target: str) -> dict:
        """What the record a form edits holds, so a posted value its source no
        longer lists is still the one it keeps (``CapabilityCommandForm._hold``)."""

        known = {option.value for option in self.target_options or ()}
        if not target or (self.target_options is not None and target not in known):
            return {}
        return capability_target_initial(self.spec, target, principal=self.principal)

    def _landing(self, result: dict, target: str) -> str:
        """The page a press that ran rests on, "" for this one, showing its result.

        A change made to one record goes back where it was pressed, else to
        that record's page; work started on no record lands on its own page;
        any other change that says only its sentence goes back where it was
        pressed. A read, or a change whose answer holds facts, answers here,
        and so does one sent from this page alone, with nowhere else to go.
        """

        back = safe_next(self.request)
        if self.spec.effect.changes and target:
            return back or target_page(self.spec, target) or self._trail()[-1][1]
        if started := _started(result):
            return started
        return back if self.spec.effect.changes and set(result) <= {"ok", "message"} else ""

    def post(self, request, name: str):
        start = self._opened()
        initial = self._held(request.POST.get("__target", ""))
        if start:
            initial.update(start)
        form = self.form_class(request.POST, request.FILES, initial=initial)
        # A page's script draws no page it is answered with, so a refusal is said to it as its sentence.
        if not form.is_valid():
            if scripted(request):
                return refusal_response(form_refusal(self.spec.name, form))
            return TemplateResponse(request, self.template_name, self._context(form), status=400)

        payload = _json_value(form.command_payload)
        target = form.cleaned_data.get("__target")
        expected_updated_at = form.cleaned_data.get("__expected_updated_at") or None
        result, replayed = run_posted(
            request,
            self.spec.name,
            payload,
            target=target,
            expected_updated_at=expected_updated_at,
        )
        if not result.get("ok") and scripted(request):
            return refusal_response(result)
        if refusal := refused(request, result, form=form):
            return TemplateResponse(request, self.template_name, self._context(form), status=refusal.status)

        target = "" if target is None else str(target)
        if landing := self._landing(result, target):
            if _started(result) and not result.get("message"):
                # The work stands on its own page, so the toast says only that it was asked for, as the button said it.
                messages.success(request, requested(form.verb, again=replayed))
            else:
                said(request, result)
            return redirect(landing)
        token = secrets.token_urlsafe(18)
        request.session["command_center_result"] = {
            "token": token,
            "command": self.spec.name,
            "payload": result,
            "replayed": replayed,
            # Only a read's: a change asked again would be made again.
            "asked": {} if self.spec.effect.changes else _asked(form, request.POST),
        }
        return redirect(command_url(self.spec.name, target, result=token, next=safe_next(request)))
