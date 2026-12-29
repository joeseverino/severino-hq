"""A change shown before it is asked for: what a form as it stands would
change, and the page a press is made from, which shows what it changes."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, override

from django import forms
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse_lazy
from pydantic import ValidationError

from hq.platform.application.action_links import Press
from hq.platform.application.approval_review import compare
from hq.platform.application.approval_subjects import Change as AskedChange
from hq.platform.application.capabilities import command_spec
from hq.platform.application.entity_links import page_url
from hq.platform.application.input_errors import MISWRITTEN, problem
from hq.platform.application.instances import started
from hq.platform.application.integration_specs import command_adapter, command_schema
from hq.platform.application.page_body import Body, Change, Confirm, Notice, Section
from hq.platform.application.pages import PAGE, PageAction, page_context
from hq.platform.application.record_errors import HostRefusal, RecordNotFound
from hq.platform.application.security import safe_next
from hq.platform.application.tables import Cell
from hq.platform.application.ui import ended
from hq.platform.core.writes import CommandPress


def would_change(asked: Any, command_type: type, changing: Callable[[Any], AskedChange]) -> Section:
    """What the form ``asked``, whose ``sends`` are the command's values, would change as it stands."""

    try:
        change = changing(command_adapter(command_type).validate_python(asked.sends)) if asked.is_valid() else None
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


def _refused(field: forms.Field, error: Mapping[str, Any]) -> str:
    """What is wrong with one value, in the field's own words where it has them."""

    if error["type"] == MISWRITTEN and (own := field.error_messages.get(MISWRITTEN)):
        return f"{field.label}: {own}"
    return ended(f"{field.label} {problem(error)[1]}")


def _compared(change: AskedChange) -> tuple[Body, ...]:
    warned = (Notice("Check first", each) for each in change.warnings)
    return *warned, Change(compare(dict(change.before or {}), dict(change.after or {}), label=""))


class QueuedPress(CommandPress):
    """A press of a command that queues work, which rests on the run it started."""

    variants: tuple[str, ...] = ("",)

    @property
    @override
    def runs(self):
        return tuple((self.submits, variant) if variant else self.submits for variant in self.variants)

    @override
    def went_to(self, answer: Mapping[str, Any]) -> str:
        return started(answer) or self.get_success_url()


class AskedPress(QueuedPress):
    """One whose page ``asks`` it first, showing what it changes."""

    http_method_names: Sequence[str] = ("get", "post")
    asks = ""
    note = ""
    # The value its question names, and the pages its page is under.
    of = "hostname"
    page_trail = (("Services", reverse_lazy("control_plane:services")),)

    def get_page_trail(self) -> tuple[tuple[str, Any], ...]:
        return self.page_trail

    def _change(self, named: Mapping[str, Any]) -> AskedChange:
        spec = command_spec(self.submits)
        about = spec.addressed.record(named, None) if spec.addressed is not None else named
        if about is None and spec.addressed is not None:
            raise RecordNotFound(spec.addressed.missing)
        change = spec.change(None, about) if spec.change is not None else None
        if not isinstance(change, AskedChange):
            raise RecordNotFound("Nothing is named to change.")
        return change

    def get(self, request: HttpRequest, *_args: Any, **_kwargs: Any) -> HttpResponse:
        spec, given = command_spec(self.submits), request.GET.dict()
        fields = command_schema(spec.command_type)["properties"]
        named = {name: value for name, value in given.items() if name in fields}
        filed = {name: value for name, value in given.items() if name not in named}
        read, press, back = {**named, **self.kwargs}, None, self.get_success_url()
        try:
            change = self._change(read)
            back, read = page_url(change.kind, change.key), {**read, **change.read}
            # It sends what its page shows, whatever a link drawn before named.
            named |= {name: value for name, value in change.read.items() if name in fields}
            pressed = Press(self.submits, dict(self.kwargs), filed, sends=named, confirms=True)
            press = PageAction.of(pressed, primary=True)
            said = (*_compared(change), *((Cell(self.note),) if self.note else ()))
        except HostRefusal as refused:
            said = (Notice("Not possible", str(refused)),)
        of = read.get(self.of, "")
        title = f"Undo the change of {of}?" if named.get("undoes") else self.asks.format(of) if of else spec.title
        context = page_context(title, trail=self.get_page_trail())
        return render(
            request, PAGE, {**context, "sections": (Confirm(said, press, safe_next(request, fallback=back)),)}
        )
