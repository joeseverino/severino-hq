"""Human execution adapter for the canonical capability registry."""

import json
import secrets
from collections.abc import Mapping
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, override

from django import forms
from django.contrib import messages
from django.db.models import Model
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.views.generic import FormView

from hq.platform.application import passkey
from hq.platform.application.absence import DoesNotApply
from hq.platform.application.action_links import Press
from hq.platform.application.capabilities import capability_spec
from hq.platform.application.command_forms import command_form_class, own_fields
from hq.platform.application.command_routes import RouteNamed, command_url
from hq.platform.application.command_targets import (
    as_here,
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
from hq.platform.application.effects import Effect
from hq.platform.application.integration_specs import (
    ON_ITS_PAGE,
    answer_type,
    capability_fields,
    capability_schema,
    requested,
)
from hq.platform.application.integration_validation import required_capability_names
from hq.platform.application.integrations import held_graph
from hq.platform.application.json_schemas import LOCAL, fields, json_schema
from hq.platform.application.labels import Listed, field_label
from hq.platform.application.linked import Linked
from hq.platform.application.page_body import Form, Notice, Readout, Section, listed as as_table
from hq.platform.application.pages import PAGE, PageAction, page_context
from hq.platform.application.payload_words import value_words
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_errors import HostRefusal, Refused
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import refusal_response
from hq.platform.application.resource_operations import OperationAsked
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next, web_principal
from hq.platform.application.tables import Cell, Fact, Field
from hq.platform.application.web_writes import posted_answer, said, scripted
from hq.platform.core.writes import CapabilityCommandMixin
lazy from hq.platform.application.approval_review import check_first
lazy from hq.platform.application.approvals import change_asked
lazy from hq.platform.application.automation_verdict import run_again
lazy from hq.platform.application.instances import opened, started, taken_by, unoffered as withheld
lazy from hq.platform.application.sequence_steps import INSTANCE

if TYPE_CHECKING:
    from hq.platform.application.integration_specs import CapabilitySpec


_SCALAR = (str, int, float, bool, type(None))


def _cell(value) -> str:
    return DoesNotApply().words if value is None else value_words(value)


def _result_projection(
    payload: dict, said: dict[str, dict[str, Any]], definitions: dict[str, Any]
) -> tuple[tuple[Fact, ...], Section | None]:
    """The facts a result states, and the one list it carries, if any.

    A result is a machine contract that a person reads as facts: its scalars
    become a definition list and its one list of flat records a table, the JSON
    kept behind a disclosure. Each is labeled as a form labels its field, from
    what the command's answer type declares of it (``said``), and a shape that
    does not fit shows the JSON alone.
    """

    facts = tuple(
        Fact(_label(key, said), Quoted(_cell(value)))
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

    answer = answer_type(spec.handler)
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
) -> Section:
    """A list of records as a table: a column for every field any record has,
    each headed and kinded as the answer type declares it."""

    names = tuple(dict.fromkeys(column for item in records for column in item))
    items = said.get(key, {}).get("items", {})
    within = _answer_fields(items, definitions) if items else {}
    columns = (
        Field(
            _label(name, within),
            kind=_column_kind(within.get(name, {})),
            title=within.get(name, {}).get("description", ""),
        )
        for name in names
    )
    rows = (tuple(Cell(_cell(item.get(column))) for column in names) for item in records)
    return Section(_label(key, said), as_table(columns, rows), id="command-result-list")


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


def _given(query, fields) -> dict[str, str | tuple[str, ...]]:
    """What ``query``, an address or a post, gives a press of the command whose ``fields`` these are."""

    held = {name: tuple(query.getlist(name)) for name in fields if name in query}
    return {name: values[0] if len(values) == 1 else values for name, values in held.items()}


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


SAVES_BLANKS = "A field you leave empty is cleared."


def _blanks(resource, url: str) -> Cell:
    """What a form that does not open holding its record's values does with a field left blank."""

    said = SAVES_BLANKS
    if not url:
        return Cell(said)
    return Cell(f"{said} To change one, edit", parts=Listed(Cell(resource.label, url, after="."), join="spaced"))


class CommandView(CapabilityCommandMixin, FormView):
    """Render and execute any permitted capability without reimplementing it."""

    runs = RouteNamed()
    template_name = PAGE
    # The command its route names, set as it dispatches.
    spec: CapabilitySpec
    form_class: Any

    @classmethod
    def read_capabilities(cls, name: str = "", **_named: Any) -> tuple[str, ...]:
        """What the command its address names asks, so its form opens to whoever may run it."""

        return required_capability_names(spec) if (spec := capability_spec(name)) else ()

    @override
    def dispatch(self, request, name: str, *args, **kwargs):
        if (spec := capability_spec(name)) is None:
            raise Http404("Unknown command.")
        self.spec, self.submits = as_here(spec), name
        self.principal = web_principal(request.user)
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
        return super().dispatch(request, name, *args, **kwargs)

    def _result(self):
        saved = self.request.session.get("command_center_result")
        token = self.request.GET.get("result", "")
        if not saved or not token or saved.get("token") != token:
            return None
        if saved.get("command") != self.spec.name:
            return None
        return saved

    def _context(self, form, press: Press, *, result=None, unoffered: str = ""):
        resource = held_graph().resources.get(self.spec.subject_resource or "")
        schema = capability_schema(self.spec)
        resource_url = route_url(resource.web_route) if resource else ""
        trail = self._trail()
        chosen, (field, state, choices) = self._chosen_target(form), self._switch(form)
        # The record it was opened for is the page's, so what refuses its press refuses the form.
        named = chosen is not None or (self.spec.target is not None and taken_by(self.spec.name) is not None)
        given = press.given or _given(self.request.POST or self.request.GET, capability_fields(self.spec))
        on = str(form["__target"].value() or "") if named else ""
        press = replace(press, target=on, given=given)
        submit = PageAction.of(press, primary=True)
        # A workflow's press none of its steps offers starts where its steps are listed.
        waits = press.answered or withheld(self.spec.name, press.target or press.given, self.principal)
        about_one = self._named_record(form, given)
        start = None if about_one else starting_page(self.spec) or (page_named("notifications") if waits else None)
        # What the page was opened for and where a switch stands, facts the form names.
        form.stands = (*filter(None, (chosen, about_one, state and Fact(self.spec.title, state))), *self._beside())
        form.opened_for_one = chosen is not None
        about = self.spec.about(web_principal(self.request.user)) if self.spec.about is not None else None
        sections = (
            self._shown(result, resource, resource_url) if result else None,
            # A field left out of a call keeps what the record holds when the
            # command is an update, and is saved as its default otherwise, from
            # every door. This form leaves a blank field out.
            # With no record chosen yet there is nothing to clear.
            Notice("", _blanks(resource, resource_url)) if chosen is not None and self._saves_blanks(schema) else None,
            self._starts(start),
            Notice("", f"{unoffered} cannot be used here.") if unoffered else None,
            *self._warned(on),
            Form(
                form,
                form.verb,
                # Cancel goes back where it was opened from, else to the trail's end.
                cancel=safe_next(self.request, fallback=trail[-1][1]),
                fields="core/_command_fields.html",
                hook="data-command-form" + (" data-command-hydrate-target" if self.spec.target_initial_fields else ""),
                submit=submit,
                switch=(field, choices),
                note=passkey.MAY_ASK if passkey.may_ask(self.spec) else "",
            ),
            # What the command says of itself under its form: how it has gone, then what it is.
            *(about.sections if about else ()),
            Section(about.label, (about.facts,), id="command-about") if about and about.facts else None,
        )
        return {
            # What a destructive command takes with it, as search says beside it.
            **page_context(
                self.spec.title, self.spec.summary if self.spec.effect is Effect.DESTRUCTIVE else "", trail=trail
            ),
            "sections": tuple(each for each in sections if each is not None),
            "form": form,
            "submit": submit,
        }

    def _warned(self, target: str) -> tuple[Notice, ...]:
        """What the command takes with it on ``target``, before its press; one refused says why on that press."""

        if not target or self.spec.change is None:
            return ()
        try:
            change = change_asked(self.spec, None, target, drawn=True)
        except HostRefusal:
            return ()
        return check_first(change.warnings) if change is not None else ()

    def _named_record(self, form, given: Mapping[str, Any]) -> Fact | None:
        """The record a press named by its command's own fields, by its title
        in place of the fields that name it, which the form still sends."""

        at = self.spec.addressed
        if at is None or not at.by or not all(map(given.get, at.by)):
            return None
        if not isinstance(record := at.record(given, self.principal), Model):
            return None
        for name in at.by:
            form.fields[name].widget = forms.HiddenInput()
        return Fact("Target", Quoted(str(record)))

    def _starts(self, start: tuple[str, str] | None) -> Notice | None:
        """Where a command that needs what only one page hands out (a held
        change, a token HQ gave a live record) starts; its form stays, for
        what an API call would send."""

        if start:
            return Notice("", Cell(f"Start from {start[0]}", start[1]), tone="info")
        if self.spec.reached_from == ON_ITS_PAGE:
            return Notice("", "Open the record this command acts on and run it from there.", tone="info")
        return None

    def _shown(self, result, resource, resource_url: str) -> Section:
        """The answer in the shape a person reads: the facts it states and the
        one list it carries. The JSON is the same answer as API and MCP see
        it, folded unless there is nothing else to show."""

        facts, table = _result_projection(result["payload"], *_answer_said(self.spec))
        back = safe_next(self.request)
        raw = Readout(json.dumps(result["payload"], indent=2, sort_keys=True))
        return Section(
            "Result",
            (
                Notice("", "Already done. Nothing ran again.", tone="info") if result.get("replayed") else Cell(),
                facts,
                table or Cell(),
                Section("Raw JSON", raw, id="command-result-json", folded=bool(facts or table)),
            ),
            id="command-result",
            presses=(
                PageAction("Back", back) if back else None,
                PageAction(f"Open {resource.label}", resource_url) if resource_url else None,
            ),
        )

    def _beside(self) -> tuple[Fact, ...]:
        """What the command says of the record this page was opened for (``Target.beside``)."""

        target, asked = self.spec.target, self.request.GET.get("target", "")
        if target is None or target.beside is None or not asked:
            return ()
        record = target.find(asked)
        return target.beside(record) if record is not None else ()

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
        sent (``Kept``), one that writes other than the fields it is sent
        (``change``), a form that opens holding the record's values, or a
        command whose every field is asked for, blanks nothing.
        """

        if not self.spec.target or self.spec.target_initial_fields or self.spec.keeps or self.spec.change:
            return False
        return bool(own_fields(schema) - set(schema.get("required", ())))

    def _switch(self, form) -> tuple[str, str, tuple[tuple[str, str], ...]]:
        """A command that sets one thing to yes or no, as its two buttons: its
        field, where it stands, and each value with its words.

        On a page opened for one record whose value the form holds, or for a
        command that declares its ``state``, it says that value and offers
        only the button that changes it.
        """

        field = form.switch
        if not field:
            return "", "", ()
        # Present where a chosen record was read into the form, else read
        # from the command's own declaration of where it stands.
        held = form.initial.get(field)
        if held is None and self.spec.state is not None:
            if not self.spec.target:
                held = self.spec.state()
            elif (record := self.spec.target.drawn(str(form["__target"].value() or ""))) is not None:
                held = self.spec.state(record)
        state = None if held is None else bool(held)
        choices = tuple(
            ("true" if value else "false", self.spec.words(variant))
            for variant, value in (("on", True), ("off", False))
            if state is not value
        )
        return field, "" if state is None else ("On" if state else "Off"), choices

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
        return Fact(field.label, Quoted(chosen.label), change)

    @override
    def get(self, request, *args, **kwargs):
        return self._page(*self.opened)

    def _page(self, start: dict[str, Any], press: Press, *, status: int = 200):
        """The page as a link opens it, its form holding ``start``."""

        request = self.request
        target = request.GET.get("target", "") if self.spec.target else ""
        initial = {"next": safe_next(request), **self._held(target)}
        named = start or _named_records(self.form_class(initial=initial), request.GET)
        result = self._result()
        # A read's form holds what it was just asked, so the next question
        # starts from the last.
        asked = result.get("asked", {}) if result else {}
        form = self.form_class(initial={**initial, **named, **asked})
        # A link that named a target the form cannot offer says so, rather than
        # opening on an empty choice that looks like the link worked.
        unoffered = "" if "__target" in initial else target
        context = self._context(form, press, result=result, unoffered=unoffered)
        return TemplateResponse(request, PAGE, context, status=status)

    @cached_property
    def opened(self) -> tuple[dict[str, Any], Press]:
        """What the form opens holding from the link that opened it, the run
        it asks again or what the workflow instance it names knows of its
        press, and that press, answered as refused where that instance no
        longer offers it."""

        press = Press(self.spec.name, confirms=True)
        if again := self.request.GET.get("again", ""):
            return run_again(self.spec.name, again) or {}, press
        if instance := self.request.GET.get(INSTANCE, ""):
            try:
                start = opened(instance, self.spec.name, self.principal)
            except HostRefusal as refusal:
                refused = replace(refusal.refused, code=Code.CONFLICT)
            else:
                return start, replace(press, given=start)
            return {}, replace(press, answered=(refused,))
        return {}, press

    def _held(self, target: str) -> dict:
        """The record a form edits, where the form may offer it, and what it
        holds, so a posted value its source no longer lists is still the one
        it keeps (``command_forms.holding``)."""

        known = {option.value for option in self.target_options or ()}
        if not target or (self.target_options is not None and target not in known):
            return {}
        return {"__target": target, **capability_target_initial(self.spec, target, principal=self.principal)}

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

    @override
    def get_form(self, form_class=None):
        """The form as it was posted."""

        start, _press = self.opened
        request = self.request
        initial = {**self._held(request.POST.get("__target", "")), **start}
        return self.form_class(request.POST, request.FILES, initial=initial)

    @override
    def get_context_data(self, **_kwargs):
        return self._context(self.form, self.opened[1])

    @override
    def post(self, request, *args, **kwargs):
        start, press = self.opened
        if not press.answered:
            chosen = request.POST.get("__target", "")
            unseen = self.spec.effect is Effect.DESTRUCTIVE and chosen != request.GET.get("target", "")
            if unseen and self._warned(chosen):
                # Chosen on this page, so what goes with it is not said yet.
                return redirect(command_url(self.spec.name, chosen, next=safe_next(request)))
            return super().post(request, *args, **kwargs)
        # The first post may have moved the workflow past the step it was pressed from.
        if (answer := posted_answer(request)) is not None:
            return self._replay(answer)
        if scripted(request):
            return refusal_response(press.answered[0])
        return self._page(start, press, status=409)

    @override
    def _answered(self, form, ran):
        return self._refuse(form, ran) if isinstance(ran, Refused) else self._went(form, *ran)

    @override
    def _replay(self, answer):
        return self._went(self.form, answer, replayed=True)

    def _went(self, form, result: dict[str, Any], replayed: bool):
        """Where a press that ran goes (``_landing``), else this page, showing its result."""

        request, target = self.request, str(self.target() or "")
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
