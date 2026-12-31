"""Form views whose write is one capability, run through ``web_writes.run_posted``.

The write side of what ``ListPageMixin`` is for the read side: a record's
create, update and delete share their steps, so they are declared once, and
none has a way to write but the runner. A resend is answered from the first
post's answer (``web_writes.posted_answer``).
"""

import mimetypes
from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import fields
from enum import Enum
from functools import cached_property
from typing import TYPE_CHECKING, Any, override
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import NoReverseMatch, Resolver404, resolve
from django.views import View
from django.views.generic.detail import SingleObjectMixin
from django.views.generic.edit import BaseCreateView, FormMixin, FormView, ModelFormMixin
lazy from django.forms import BaseForm

from hq.platform.application.action_links import Press
from hq.platform.application.command_routes import RouteNamed, Runs
from hq.platform.application.contracts import route_url
from hq.platform.application.labels import SAVE_CHANGES, Listed
from hq.platform.application.page_body import Confirm, Form
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.records.commands import records_for
from hq.platform.application.routes import reverse
from hq.platform.application.tables import Cell
from hq.platform.application.web_writes import form_payload, in_one, posted_answer, run_posted, said, scripted
from hq.platform.core.web_refusals import form_refusal, say_refused
lazy from hq.platform.application.capabilities import Ran, capability_words, command_spec, refusal
lazy from hq.platform.application.command_fields import for_agents
lazy from hq.platform.application.command_forms import command_form_class, switch_field
lazy from hq.platform.application.command_targets import record_options
lazy from hq.platform.application.entity_links import page_of
lazy from hq.platform.application.integration_specs import capability_schema
lazy from hq.platform.application.integrations import held_graph
lazy from hq.platform.application.record_errors import Refused
lazy from hq.platform.application.records.declaration import Records
lazy from hq.platform.application.references import ReferenceField
lazy from hq.platform.application.refusal_status import refusal_response
lazy from hq.platform.application.security import opened_from, safe_next, web_principal
lazy from hq.platform.core.demo_mode import showing_demo

if TYPE_CHECKING:
    from django.http import HttpRequest
    from django.utils.functional import _StrPromise

    from hq.platform.application.page_body import Body

    # Django's own views take no type parameters at runtime.
    class _FormView(FormMixin[BaseForm]):
        def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            raise NotImplementedError

    _ModelFormView = ModelFormMixin[Any, Any]
    _ModelView = SingleObjectMixin[Any]
else:
    _FormView = FormMixin
    _ModelFormView = ModelFormMixin
    _ModelView = SingleObjectMixin


class PostedOnce(_FormView):
    """A form view whose write acts once per drawing of its form.

    A resend the form still takes runs again under its key, which answers it
    as the first post was answered, or refuses it as a different request. One
    the first post made impossible (a slug now taken, a record now gone) is
    answered from that first answer instead of refused.

    Each write mixin takes the Django mixin whose hooks it overrides as a
    base, so the method order puts it ahead of that mixin in any view it is
    composed into, however its other bases order ``ContextMixin``.
    """

    # The form view it is mixed into sets it as it dispatches.
    request: HttpRequest

    def post(self, request, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            return super().post(request, *args, **kwargs)
        except Http404:
            answer = posted_answer(request)
            if answer is None:
                raise
            return self._replay(answer)

    def capability(self, form: BaseForm) -> str:
        """The capability this post runs."""

        raise NotImplementedError

    def press(self, form: BaseForm) -> Press | None:
        """What sending ``form`` asks, as far as its address says; None for a
        view that names no one command."""

        return None

    @cached_property
    def form(self) -> Any:
        """The form its page draws: the one refused, with why, else as it is first asked."""

        return self.get_form()

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        return super().get_context_data(**{"form": self.form} | kwargs)

    def form_invalid(self, form: BaseForm) -> HttpResponse:
        self.form = form
        answer = posted_answer(self.request)
        return self._refuse(form, form_refusal(self.capability(form), form)) if answer is None else self._replay(answer)

    def _replay(self, answer: dict[str, Any]) -> HttpResponse:
        """Where the write's ``answer`` goes, said again: the first post's or a resend's."""

        raise NotImplementedError

    def _refuse(self, form: BaseForm, refused: Refused) -> HttpResponse:
        """Why the form or its write was refused, with the refusal's status: its
        sentence to a page's script, which draws no page it is answered with,
        else on the page (``_drawn_refused``)."""

        return refusal_response(refused) if scripted(self.request) else self._drawn_refused(form, refused)

    def _drawn_refused(self, form: BaseForm, refused: Refused) -> HttpResponse:
        """The form again, carrying why it was refused."""

        if form.is_valid():
            say_refused(self.request, refused, form=form)
        self.form = form
        response = super().form_invalid(form)
        response.status_code = refused.status
        return response

    def _answered(self, form: BaseForm, ran: Ran | Refused) -> HttpResponse:
        return self._refuse(form, ran) if isinstance(ran, Refused) else self._replay(ran.answer)


class RecordWrite(PostedOnce, _ModelView):
    """How a record's write is named by its answer.

    ``result_key`` is where the answer nests the record, ``identity_attr`` the
    model field its capabilities target it by, and ``identity_result_key``
    that identity in the answer where it is named otherwise. A plain record
    domain's are read off its ``Records`` declaration; a write of any other
    model declares the first two.
    """

    # The model view it is mixed into sets it as it dispatches.
    object: Any

    @property
    def records(self) -> Records:
        return records_for(self.model)

    @property
    def result_key(self) -> str:
        return self.records.noun

    @property
    def identity_attr(self) -> str:
        return self.records.lookup

    @property
    def identity_result_key(self) -> str:
        return "id" if self.identity_attr == "pk" else ""

    def stored_identity(self) -> Any:
        """The record's identity as stored, which a form being saved may already have
        changed, as a target is sent: a number, or text (a UUID's)."""

        identity = getattr(self.get_object(), self.identity_attr)
        return identity if isinstance(identity, int) else str(identity)

    def reload(self, answer: Mapping[str, Any]) -> Any:
        """The saved record, as a model instance the URL can be taken from."""

        key = self.identity_result_key or self.identity_attr
        return self.model._default_manager.get(**{self.identity_attr: answer[self.result_key][key]})

    def _went_back(self, answer: dict[str, Any], home: str) -> HttpResponse:
        """Back to the page the form was opened from, else ``home``; never to
        the record's own page as it stood, where that is no longer its page."""

        said(self.request, answer)
        if not hasattr(self, "object"):
            # Sent again once its record had gone, so which page was its own is not known.
            return redirect(home)
        stood = page_of(self.object)
        return redirect(opened_from(self.request, home, gone=(stood,) if stood != home else ()) or home)


class CapabilityFormMixin(RecordWrite, _ModelFormView):
    """Create or update a record from its command's form through its capabilities.

    For ``CreateView`` and ``UpdateView``: ``creates`` and ``updates`` name
    them, the update targeted at the record as stored. A single-row record,
    whose update takes no target, is an ``UpdateView`` alone, on its one row,
    or with none while no row is stored. The form's values are sent as the
    command's payload (``form_payload``), and a refusal's field problems land
    beside their fields.
    """

    @property
    def creates(self) -> str:
        return ""

    @property
    def updates(self) -> str:
        return ""

    def dispatch(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """An edit a demo refuses never opens: its form would draw what the record holds."""

        if (
            showing_demo()
            and not isinstance(self, BaseCreateView)
            and (record := self.get_object()) is not None
            and (why := refusal(self.updates, "" if self.one_row else str(self.stored_identity()))) is not None
        ):
            say_refused(request, why)
            return redirect(page_of(record) or reverse("dashboard"))
        return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]  # the view it is mixed into

    @property
    def one_row(self) -> bool:
        """Whether its record is a single row, which its update names by taking no target."""

        return bool(self.updates) and not command_spec(self.updates).target

    def get_object(self, queryset: Any = None) -> Any:
        if self.one_row:
            return (self.get_queryset() if queryset is None else queryset).first()
        return super().get_object(queryset)

    def reload(self, answer: Mapping[str, Any]) -> Any:
        return self.get_object() if self.one_row else super().reload(answer)

    @override
    def capability(self, form: BaseForm) -> str:
        return self.creates if self.adding else self.updates

    @property
    def adding(self) -> bool:
        return getattr(self, "object", None) is None

    @override
    def press(self, form: BaseForm) -> Press | None:
        if self.adding and self.creates:
            return Press(self.creates, given=self.request.GET.dict())
        return Press(self.updates, "" if self.one_row else str(self.stored_identity()))

    @property
    def runs(self) -> Runs:
        """The command a control for it opens this form to run (``command_routes.command_route``):
        a create view's create, an update view's update."""

        return (self.creates if isinstance(self, BaseCreateView) else self.updates,)

    def get_form_kwargs(self) -> dict[str, Any]:
        """The form changes a copy of its record, so the page reads the record
        as stored.

        A ``ModelForm`` writes what it cleaned onto its instance before it knows
        the whole form is valid (``BaseModelForm._post_clean``), and an edit
        view's instance is ``self.object``: a refused edit would title the page
        and link its trail by the values it refused. The write goes through the
        capability, never ``form.save()``, so the copy is never what is saved.
        """

        kwargs = super().get_form_kwargs()
        if kwargs.get("instance") is not None:
            kwargs["instance"] = copy(kwargs["instance"])
        return kwargs

    def form_valid(self, form: BaseForm) -> HttpResponse:
        name = self.capability(form)
        payload = form_payload(form, command_spec(name))
        target = None if self.adding or self.one_row else self.stored_identity()
        return self._answered(form, run_posted(self.request, name, payload, target=target))

    def _replay(self, answer: dict[str, Any]) -> HttpResponse:
        return self._went_back(answer, self.reload(answer).get_absolute_url())


def deletes(name: str, rest: str) -> tuple[Cell]:
    """What deleting one record does, in a sentence that stresses its name."""

    return (Cell("Deletes", parts=Listed(Cell(name, name=True), Cell(rest), join="spaced")),)


class CapabilityDeleteMixin(RecordWrite, PageMixin):
    """Delete a record through its capability (``deletes``), confirmed by its own identity
    once its page has said what goes with it (``consequences``).

    For ``DeleteView``.
    """

    # The ``DeleteView`` it is mixed into names it.
    success_url: str | _StrPromise
    kwargs: dict[str, Any]

    @property
    def deletes(self) -> str:
        return ""

    @property
    def runs(self) -> Runs:
        return (self.deletes,)

    @override
    def capability(self, form: BaseForm) -> str:
        return self.deletes

    def consequences(self) -> tuple[Body, ...]:
        """What the delete takes with it, and what stays."""

        raise NotImplementedError

    @override
    def body(self) -> tuple[Confirm]:
        press = PageAction.of(Press(self.deletes, dict(self.kwargs), confirms=True))
        return (Confirm(self.consequences(), press, page_of(self.object) or str(self.success_url)),)

    def form_valid(self, form: BaseForm) -> HttpResponse:
        identity = self.stored_identity()
        ran = run_posted(self.request, self.deletes, {}, target=identity)
        return self._answered(form, ran)

    def _replay(self, answer: dict[str, Any]) -> HttpResponse:
        return self._went_back(answer, str(self.success_url))

    @override
    def _drawn_refused(self, form: BaseForm, refused: Refused) -> HttpResponse:
        # The confirmation page draws no form of its own to carry an error.
        say_refused(self.request, refused)
        return super()._drawn_refused(form, refused)


class CommandForm(CapabilityFormMixin, PageMixin):
    """A record's form, derived from the command its create sends, so each
    field says what that command says of it at every door.

    For ``CreateView`` and ``UpdateView``.
    ``field_order`` orders the fields where the command's order is not a
    person's, and ``form_note`` says what saving does. It closes with
    its create's words and Cancel to where its records are ``listed`` for a new
    one, Save changes and Cancel to the record for an edit.
    """

    field_order: tuple[str, ...] = ()
    form_note = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "form_class" in vars(cls):
            raise ImproperlyConfigured(f"{cls.__name__} names a form; a record's form is built from its command.")

    @property
    def listed(self) -> str:
        raise NotImplementedError

    def get_form_verb(self) -> str:
        """What makes a new one: its create command's words."""

        return capability_words(self.creates)

    @override
    def body(self) -> tuple[Form]:
        # The record as stored, which a refused edit's form does not hold.
        verb, home = (
            (self.get_form_verb(), self.listed)
            if self.object is None
            else (SAVE_CHANGES, self.object.get_absolute_url())
        )
        return (Form(self.form, verb, cancel=home, note=self.form_note),)

    def get_form_class(self) -> Any:
        return _command_form(self.request, self.creates, self.field_order)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs.pop("instance", None)
        if not self.adding:
            spec = command_spec(self.updates)
            if (kept := spec.keeps) is None:
                raise ImproperlyConfigured(f"{self.updates} keeps nothing of the record, so its form opens empty.")
            stored = kept.read(spec.target.record(self.stored_identity())) if spec.target else kept.read()
            kwargs["initial"] = {**stored, **kwargs["initial"]}
            kwargs["held_names"] = {
                column.name: getattr(self.object, column.name_attname)
                for column in type(self.object)._meta.get_fields()
                if isinstance(column, ReferenceField)
            }
        return kwargs


class RecordFormMixin(CommandForm):
    """Create or update a plain record domain's record through the create and
    update capabilities its declaration derives. Its help, its verb and its
    way back come from the declaration too, so it reads as the command's page
    does. A view names its ``model``.
    """

    @property
    def creates(self) -> str:
        return f"{self.records.noun}.create"

    @property
    def updates(self) -> str:
        return f"{self.records.noun}.update"

    @property
    @override
    def listed(self) -> str:
        return route_url(held_graph().resources[self.records.resource].web_route)


class RecordDeleteMixin(CapabilityDeleteMixin):
    """Delete a plain record domain's record through its declared delete capability.

    For ``DeleteView``.
    """

    @property
    def deletes(self) -> str:
        return f"{self.records.noun}.delete"


class CommandFormPage(CommandForm):
    """A record's form whose create goes through a named command (``creates``)
    rather than its domain's declaration, its records listed at ``listed_route``."""

    listed_route = ""

    @property
    @override
    def listed(self) -> str:
        return reverse(self.listed_route)


def _command_form(request: HttpRequest, name: str, drawn: tuple[str, ...] = (), *, pressed: bool = False) -> Any:
    """The form the command ``name``'s own fields make, those a person fills,
    in ``drawn``'s order where given, each saying what the command says of it.

    One ``pressed`` is read from a control and never drawn: it offers no menu
    of records, since the command itself refuses one that is not there, and
    the press is its own confirmation."""

    spec = command_spec(name)
    drawn = drawn or tuple(
        item.name for item in fields(spec.command_type) if item.name not in for_agents(spec.command_type)
    )
    if pressed:
        return command_form_class(spec, fields=drawn, confirms=False)
    offered = record_options(capability_schema(spec), principal=web_principal(request.user))
    return command_form_class(spec, fields=drawn, record_choices=offered)


class CapabilityCommandMixin(PostedOnce):
    """A plain form whose submit runs a capability (``submits``), from a page
    that then shows itself again (``success_url_name``).

    For ``FormView``. The form's values are the command's ``payload`` on the
    record ``target`` names; a view that names no form gets its command's. A
    form running several commands names the one a post runs (``capability``)
    and declares them all as ``runs``. ``target_argument`` names the route's
    argument that is the record it runs on. It goes back where it was opened
    from (``opened_from``), else ``home``.
    """

    # The route's arguments, which the view it is mixed into sets as it dispatches.
    kwargs: dict[str, Any]
    submits = ""
    success_url_name = ""
    target_argument = ""

    @property
    def runs(self) -> Runs:
        return (self.submits,)

    @override
    def capability(self, form: BaseForm) -> str:
        return self.submits

    def target(self) -> str | int | None:
        """The record it runs on: its route's (``target_argument``), else the
        posted ``__target``; None for a command that takes none."""

        if self.target_argument:
            return self.kwargs[self.target_argument]
        return self.request.POST.get("__target", "").strip() or None

    @override
    def press(self, form: BaseForm) -> Press | None:
        if not self.submits:
            return None
        target = self.target()
        return Press(self.submits, "" if target is None else str(target), self.request.GET.dict())

    def payload(self, form: BaseForm) -> dict[str, Any]:
        """What the form sends its capability: its values as the command takes them."""

        return form_payload(form, command_spec(self.capability(form)))

    def get_form_class(self) -> Any:
        return self.form_class or _command_form(self.request, self.submits)

    def home(self) -> str:
        """Where it goes when it was opened from nowhere: ``success_url_name``,
        given the route's own arguments where it takes them."""

        try:
            return reverse(self.success_url_name, kwargs=self.kwargs)
        except NoReverseMatch:
            return reverse(self.success_url_name)

    def get_success_url(self) -> str:
        home = self.home()
        return opened_from(self.request, home) or home

    def went_to(self, answer: dict[str, Any]) -> str:
        """Where a post whose command ran goes: ``get_success_url``, or where
        the answer says, for a view whose way back depends on it."""

        return self.get_success_url()

    def refused_to(self) -> str:
        """Where a press its command refused goes back to."""

        return self.get_success_url()

    def form_valid(self, form: BaseForm) -> HttpResponse:
        # A form drawn holding its record's revision sends it, so an edit
        # made over another since is refused rather than written over it.
        expected = form.cleaned_data.get("expected_updated_at") or None
        name, payload = self.capability(form), self.payload(form)
        ran = run_posted(self.request, name, payload, target=self.target(), expected_updated_at=expected)
        return self._answered(form, ran)

    def _replay(self, answer: dict[str, Any]) -> HttpResponse:
        said(self.request, answer)
        return redirect(self.went_to(answer))


class Answer(Enum):
    """What a press answers once its command ran."""

    # Back where it was pressed, saying what the command said.
    BACK = "back"
    # Back where it was pressed, saying nothing, since the control it was
    # pressed on shows where it stands.
    QUIET = "quiet"
    # To a page's script, nothing, since the script draws the change itself;
    # a plain post goes back.
    IN_PLACE = "in_place"
    # The file the command's answer holds, its ``filename`` and ``content``.
    FILE = "file"


class CommandPress(CapabilityCommandMixin, FormView):
    """A control's press of one command (``submits``) on a route with no page
    of its own: it takes a POST alone, sends what the control posts as the
    command's form reads it, and answers as ``answers`` says. A refusal is
    said where it was pressed: to a page's script as its sentence, else on the
    page it goes back to. One with no more to say than its command and that
    page is its route: ``CommandPress.as_view(submits=…, success_url_name=…)``.

    The command's fields are those the control posts, overruled by the
    values its route fixes (``fixed``) and by each of the route's arguments
    that names one, so a post cannot change what its address names. A
    command on a record takes it from ``target_argument``, else from the
    posted ``__target``. The press is its own confirmation.

    ``flips`` makes it a switch that posts no value: it sends the command's
    switch as the opposite of where the command says it stands
    (``CapabilitySpec.state``).
    """

    http_method_names: Sequence[str] = ("post",)
    answers = Answer.BACK
    flips = False
    fixed: Mapping[str, str] = frozendict()

    @classmethod
    def as_view(cls, **initkwargs: Any) -> Any:
        """The press at one route, refused as the route is made where it names no command or no page to go back to."""

        if missing := [
            name for name in ("submits", "success_url_name") if not (initkwargs.get(name) or getattr(cls, name))
        ]:
            raise ImproperlyConfigured(f"A route of {cls.__name__} names no {' and no '.join(missing)}.")
        return super().as_view(**initkwargs)

    @cached_property
    def _form(self) -> Any:
        return self.form_class or _command_form(self.request, self.submits, pressed=True)

    def get_form_class(self) -> Any:
        return self._form

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        if "data" not in kwargs:
            # Its confirmation, which posts nothing yet.
            return kwargs
        data = kwargs["data"].copy()
        # The record it runs on travels beside the fields, never as one of them.
        data.pop("__target", None)
        for name, value in {**self.kwargs, **self.fixed}.items():
            if name in self.fixed or name in self._form.base_fields:
                data[name] = str(value)
        kwargs["data"] = data
        return kwargs

    def payload(self, form: BaseForm) -> dict[str, Any]:
        sent = form_payload(form, command_spec(self.capability(form)), pressed=True)
        if self.flips:
            spec = command_spec(self.submits)
            switch = switch_field(spec)
            if not switch or spec.state is None or spec.target:
                raise ImproperlyConfigured(f"{spec.name} is no switch that says where it stands.")
            sent[switch] = not spec.state()
        return sent

    @override
    def _drawn_refused(self, form: BaseForm, refused: Refused) -> HttpResponse:
        say_refused(self.request, refused)
        return redirect(self.refused_to())

    def _replay(self, answer: dict[str, Any]) -> HttpResponse:
        if self.answers is Answer.FILE:
            return attachment(answer["content"], answer["filename"])
        if self.answers is Answer.IN_PLACE and scripted(self.request):
            return HttpResponse(status=204)
        if self.answers is not Answer.QUIET:
            said(self.request, answer)
        return redirect(self.went_to(answer))


def attachment(body: str, filename: str) -> HttpResponse:
    """``body`` handed over as the file ``filename``, typed by its extension, never kept by a cache."""

    media = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    response = HttpResponse(body, content_type=f"{media}; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


def press_at(url: str) -> tuple[str, dict[str, Any], str | int | None] | None:
    """What a press posting nothing to ``url`` runs: the command its route
    ``submits``, the fields its address fixes, and the record it names;
    None for an address no ``CommandPress`` answers."""

    try:
        match = resolve(urlsplit(url).path)
    except Resolver404:
        return None
    view = getattr(match.func, "view_class", None)
    if view is None or not issubclass(view, CommandPress):
        return None
    given: dict[str, Any] = getattr(match.func, "view_initkwargs", {})
    submits = given.get("submits") or view.submits
    named = {each.name for each in fields(command_spec(submits).command_type)}
    sent = {**match.kwargs, **(given.get("fixed") or view.fixed)}
    argument = given.get("target_argument") or view.target_argument
    target = match.kwargs.get(argument) if argument else None
    return submits, {name: value for name, value in sent.items() if name in named}, target


class PressEach(View):
    """One press of a command at several addresses, each a press a control
    was drawn with (a family's items in Notifications, ``notifications.PRESS_EACH``),
    run as that press alone would run: through the capability runner as the
    signed-in person, so each is authorized, audited and refused on its own
    (an update whose head moved since it was drawn says so), and all of them
    said together, under the
    post's retry key in its place, so a resend acts once. An address that
    runs another command than the one its route names is passed over."""

    http_method_names = ("post",)
    runs = RouteNamed()
    success_url_name = "notifications"

    def post(self, request: HttpRequest, name: str) -> HttpResponse:
        answers, refusals = [], []
        for url in dict.fromkeys(request.GET.getlist("press")):
            pressed = press_at(url)
            if pressed is None or pressed[0] != name:
                continue
            name, payload, target = pressed
            ran = run_posted(request, name, payload, target=target)
            if isinstance(ran, Refused):
                refusals.append(ran.said)
            else:
                answers.append(ran.answer)
        said(request, *answers)
        if refusals:
            messages.error(request, in_one(refusals))
        return redirect(safe_next(request, fallback=reverse(self.success_url_name)))


__all__ = [
    "Answer",
    "CapabilityCommandMixin",
    "CapabilityDeleteMixin",
    "CapabilityFormMixin",
    "CommandPress",
    "PressEach",
    "RecordDeleteMixin",
    "RecordFormMixin",
    "RecordWrite",
    "attachment",
]
