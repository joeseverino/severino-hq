"""A change shown before it is asked for: what a form as it stands would
change, and the page a press is made from, which shows what it changes."""

from collections.abc import Callable, Mapping, Sequence
from functools import cached_property
from typing import Any, override

from django import forms
from django.urls import reverse_lazy
from django.views.generic import FormView
from pydantic import ValidationError

from hq.platform.application.action_links import Press
from hq.platform.application.approval_review import check_first, compare
from hq.platform.application.approval_subjects import Change as AskedChange
from hq.platform.application.capabilities import command_spec
from hq.platform.application.change_flow import UNDO
from hq.platform.application.entity_links import page_url
from hq.platform.application.input_errors import MISWRITTEN, problem
from hq.platform.application.instances import started
from hq.platform.application.integration_specs import command_adapter, command_schema
from hq.platform.application.labels import SAVE_CHANGES
from hq.platform.application.page_body import Body, Change, Confirm, Form, Notice, Section
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.record_errors import HostRefusal, RecordNotFound
from hq.platform.application.records.commands import EDIT
from hq.platform.application.security import safe_next
from hq.platform.application.tables import Cell
from hq.platform.application.ui import ended
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress


def _refused(field: forms.Field, error: Mapping[str, Any]) -> str:
    """What is wrong with one value, in the field's own words where it has them."""

    if error["type"] == MISWRITTEN and (own := field.error_messages.get(MISWRITTEN)):
        return f"{field.label}: {own}"
    return ended(f"{field.label} {problem(error)[1]}")


def _compared(change: AskedChange) -> tuple[Body, ...]:
    return *check_first(change.warnings), Change(compare(dict(change.before or {}), dict(change.after or {}), label=""))


class _Queued(CapabilityCommandMixin):
    """A command that queues work, whose post rests on the run it started."""

    variants: tuple[str, ...] = ("",)

    @property
    @override
    def runs(self):
        return tuple((self.submits, variant) if variant else self.submits for variant in self.variants)

    @override
    def went_to(self, answer: Mapping[str, Any]) -> str:
        return started(answer) or self.get_success_url()


class QueuedPress(_Queued, CommandPress):
    """A press of one, on a route with no page of its own."""


class ChangeForm(_Queued, PageMixin, FormView):
    """One form that adds a thing or changes one, over what it would change as
    it stands. Its form class ``sends`` the command's values, once valid."""

    # What the command would change, and the word that sends a new one.
    changing: Callable[[Any], AskedChange]
    adds = "Add"

    @property
    def edits(self) -> str:
        """The name of what it changes; "" for a new one."""

        raise NotImplementedError

    @property
    def cancel(self) -> str:
        return self.get_success_url()

    @override
    def get_page_title(self) -> str:
        return f"{EDIT} {self.edits}"

    @override
    def payload(self, form: Any) -> dict[str, Any]:
        return form.sends

    def _change(self) -> Section:
        """What it would change, asked again as its fields change."""

        # Before it is sent, it is as its fields open.
        opened = {**self.get_form_kwargs(), "data": self.get_initial()}
        asked = self.form if self.form.is_bound else self.get_form_class()(**opened)
        adapter = command_adapter(command_spec(self.submits).command_type)
        try:
            change = self.changing(adapter.validate_python(asked.sends)) if asked.is_valid() else None
        except ValidationError as refused:
            # Only what was typed is refused: the rest is yet to be.
            errors = ((str(error["loc"][0]), error) for error in refused.errors() if error["loc"])
            told = [_refused(asked.fields[name], error) for name, error in errors if asked.cleaned_data.get(name)]
            return Section("Change", Notice("Not possible", " ".join(told)) if told else (), asks=True)
        except HostRefusal as refused:
            return Section("Change", Notice("Not possible", str(refused)), asks=True)
        if change is None:
            return Section("Change", (), asks=True)
        if change.already:
            return Section("Change", (), asks="nothing")
        return Section("Change", _compared(change), aside=change.label, asks=True)

    regions = frozendict({"change": _change})

    @override
    def body(self) -> tuple[Form, Section]:
        return Form(self.form, SAVE_CHANGES if self.edits else self.adds, cancel=self.cancel), self._change()


class AskedPress(PageMixin, QueuedPress):
    """One whose page ``asks`` it first, showing what it changes."""

    http_method_names: Sequence[str] = ("get", "post")
    asks = ""
    note = ""
    # The value its question names, and the pages its page is under.
    of = "hostname"
    page_trail = (("Services", reverse_lazy("control_plane:services")),)

    def _change(self, named: Mapping[str, Any]) -> AskedChange:
        spec = command_spec(self.submits)
        about = spec.addressed.record(named, None) if spec.addressed is not None else named
        if about is None and spec.addressed is not None:
            raise RecordNotFound(spec.addressed.missing)
        change = spec.change(None, about) if spec.change is not None else None
        if not isinstance(change, AskedChange):
            raise RecordNotFound("Nothing was chosen to change.")
        return change

    @cached_property
    def question(self) -> tuple[str, Confirm]:
        """What it asks, and what is said under that before the press."""

        spec, given = command_spec(self.submits), self.request.GET.dict()
        fields = command_schema(spec.command_type)["properties"]
        named = {name: value for name, value in given.items() if name in fields}
        filed = {name: value for name, value in given.items() if name not in named}
        read, press, back = {**named, **self.kwargs}, None, self.get_success_url()
        try:
            change = self._change(read)
            back, read = page_url(change.kind, change.key), {**read, **change.read}
            # It sends what its page shows, whatever a link drawn before named.
            named |= {name: value for name, value in change.read.items() if name in fields}
            # One route takes several of its command's modes: one that names what it undoes is that.
            mode = UNDO if named.get("undoes") else next(each for each in self.variants if each != UNDO)
            pressed = Press(self.submits, dict(self.kwargs), filed, variant=mode, sends=named, confirms=True)
            press = PageAction.of(pressed, primary=True)
            # With nothing before it there is no earlier state to go back to.
            note = self.note if any((change.before or {}).values()) else ""
            said = (*_compared(change), *((Cell(note),) if note else ()))
        except HostRefusal as refused:
            said = (Notice("Not possible", str(refused)),)
        of = read.get(self.of, "")
        title = f"Undo the change of {of}?" if named.get("undoes") else self.asks.format(of) if of else spec.title
        return title, Confirm(said, press, safe_next(self.request, fallback=back))

    @override
    def get_page_title(self) -> str:
        return self.question[0]

    @override
    def body(self) -> tuple[Confirm]:
        return (self.question[1],)
