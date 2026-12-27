"""Publishing a site: its form, which says the lines it would write in git as
it is filled, and the page each other press of a site's or its server's is
made from, which shows what it changes."""

from collections.abc import Mapping, Sequence
from functools import cached_property
from typing import Any, override

from django import forms
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.generic import FormView
from pydantic import ValidationError

from hq.platform.application.action_links import Press
from hq.platform.application.approval_review import compare
from hq.platform.application.approval_subjects import Change as AskedChange
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_forms import command_fields
from hq.platform.application.entity_links import page_url
from hq.platform.application.input_errors import problem
from hq.platform.application.instances import started
from hq.platform.application.integration_specs import command_adapter, command_schema
from hq.platform.application.labels import SAVE_CHANGES
from hq.platform.application.machines import containers_by_host
from hq.platform.application.page_body import Body, Change, Confirm, Form, Notice, Section
from hq.platform.application.pages import PAGE, PageAction, PageMixin, page_context
from hq.platform.application.record_errors import HostRefusal, RecordNotFound
from hq.platform.application.records.commands import EDIT
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next
from hq.platform.application.site_publish import CHANGE, PUBLISH, RETRY, PublishCommand, changing, stays
from hq.platform.application.site_servers import (
    LETS_IN,
    PLAIN,
    SiteServer,
    machine_behind,
    server_of,
    site_servers,
)
from hq.platform.application.tables import Cell
from hq.platform.application.ui import ended
from hq.platform.application.url_query import with_query
from hq.platform.application.whereabouts import front_door, holder, ports_held
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress

from .names import normalized_hostname

# The choice of an app HQ does not see, which asks for its server and port.
OTHER = "other"
# What its command takes of a person, in the order it asks.
_ASKED = ("hostname", "server", "upstream", "snippet", "note", "renames")


def _apps(server: SiteServer) -> dict[str, str]:
    """Each port an app answers on at a server, by the choice that names it,
    but those of what takes its web traffic."""

    return {
        f"{server.name} {port}": f"{each.name} · {server.name}:{port}"
        for each in sorted(containers_by_host().get(server.name, ()), key=lambda each: each.name)
        if each.name != front_door(server.name)
        for port in ports_held(server.name, each.name)
        if holder(server.name, port)
    }


class SiteForm(forms.Form):
    """What an operator says to publish a site: its command's fields, with
    the apps HQ sees in place of a server and a port."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        said, servers = command_fields(PublishCommand, *_ASKED), site_servers().values()
        has, keeps = {each for server in servers for each in server.offered}, self.initial.get("renames", "")
        # Each answer once, by the first snippet that gives it: HQ picks among those that do.
        answers = {LETS_IN[each]: each for each in reversed(LETS_IN) if each in has}

        def chosen(name: str, choices: list[tuple[str, str]]) -> forms.ChoiceField:
            return forms.ChoiceField(label=said[name].label, choices=choices, required=False)

        apps = [choice for each in servers for choice in _apps(each).items()]
        self.fields |= {
            "hostname": said["hostname"],
            "app": forms.ChoiceField(label="App", choices=[("", "Choose an app"), *apps, (OTHER, "Another app")]),
            "server": chosen("server", [(each.name, each.name) for each in servers]),
            "upstream": said["upstream"],
            "snippet": chosen("snippet", [(each, words) for words, each in reversed(answers.items())]),
            "note": said["note"],
            "renames": said["renames"],
        }
        self.fields["upstream"].required = False
        self.fields["upstream"].widget.attrs["inputmode"] = "numeric"
        # What is not chosen is not asked: one way in is no choice, and a snippet
        # made for its site stays. One that hands it to another machine takes a port there.
        own, at = self.initial.get("snippet") == "", self.initial.get("at")
        if at:
            self.fields["upstream"].label = f"Port on {at}"
        asks = {"renames": False, "snippet": len(answers) > 1 and not own, "hostname": not stays(keeps)}
        for name, asked in {**asks, "app": not at, "server": not at}.items():
            if not asked:
                self.fields[name].widget = forms.HiddenInput()

    @staticmethod
    def holding(name: str, said: Mapping[str, str] = frozendict()) -> dict[str, Any]:
        """What it opens holding for ``name``: its site as it is served, where
        it is, under what a press ``said`` of it, its app by the port it goes to."""

        served = server_of(name)
        site = served.site(name) if served is not None else None
        held: dict[str, Any] = {"snippet": PLAIN, "hostname": name}
        if served is not None and site is not None:
            held |= {**site, "server": served.name, "renames": name}
            if (at := machine_behind(served, name)) != served.name:
                held |= {"app": OTHER, "at": at}
        held |= said
        if (lets_in := LETS_IN.get(held["snippet"])) is None:
            held["snippet"] = ""
        elif lets_in == LETS_IN[PLAIN]:
            held["snippet"] = PLAIN
        server = site_servers().get(held.get("server", ""))
        if "app" not in held and server is not None and "upstream" in held:
            listed = f"{server.name} {held['upstream']}"
            held["app"] = listed if listed in _apps(server) else OTHER
        return held

    @property
    def sends(self) -> dict[str, Any]:
        """The command's payload, of a form that is valid."""

        # A port left out is said to be missing, never to be malformed, and a snippet
        # made for its site is one HQ keeps.
        said = {
            name: said for name in _ASKED if (said := self.cleaned_data[name]) or name not in ("upstream", "snippet")
        }
        server, _, upstream = self.cleaned_data["app"].partition(" ")
        return said if server == OTHER else said | {"server": server, "upstream": upstream}


class SitePublishView(CapabilityCommandMixin, PageMixin, FormView):
    """The one form that publishes a site or changes it, over the lines it would write."""

    submits = PUBLISH
    form_class = SiteForm
    success_url_name = "control_plane:services"
    page_trail = (("Services", reverse_lazy("control_plane:services")),)

    @property
    @override
    def runs(self):
        return (PUBLISH, (PUBLISH, CHANGE), (PUBLISH, RETRY))

    @override
    def dispatch(self, request, *args, **kwargs):
        """Where no server takes its sites from git, a service starts at its
        name. The address of a site's change says which it is of, whatever
        name is typed over it since."""

        if not site_servers():
            return redirect("control_plane:service_start")
        if request.method == "GET" and "renames" not in request.GET and self.changes:
            return redirect(with_query(request.get_full_path(), {"renames": self.named}))
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def named(self) -> str:
        return normalized_hostname(self.request.GET.get("renames") or self.request.GET.get("hostname", ""))

    @property
    def changes(self) -> bool:
        """Whether it was opened on a site a server serves already."""

        return server_of(self.named) is not None

    @override
    def get_page_title(self):
        return f"{EDIT} {self.named}" if self.changes else "Publish a site"

    @override
    def get_initial(self):
        return SiteForm.holding(self.named, self.request.GET.dict())

    @override
    def payload(self, form):
        return form.sends

    @override
    def went_to(self, answer):
        return started(answer) or self.get_success_url()

    def _lines(self) -> Section:
        """What the form as it stands would write, and the file that goes in."""

        asked = self.form if self.form.is_bound else SiteForm(self.get_initial(), initial=self.get_initial())
        try:
            command = command_adapter(PublishCommand).validate_python(asked.sends) if asked.is_valid() else None
            change = changing(command) if command is not None else None
        except ValidationError as refused:
            # Only what was typed is refused: the rest is yet to be.
            errors = ((str(error["loc"][0]), problem(error)[1]) for error in refused.errors() if error["loc"])
            told = [ended(f"{asked.fields[name].label} {why}") for name, why in errors if asked.cleaned_data.get(name)]
            if told:
                return Section("Change", Notice("Not possible", " ".join(told)), asks=True)
            change = None
        except HostRefusal as refused:
            return Section("Change", Notice("Not possible", str(refused)), asks=True)
        if change is None:
            return Section("Change", (), asks=True)
        if change.already:
            return Section("Change", (), asks="nothing")
        return Section("Change", _compared(change), aside=change.label, asks=True)

    regions = frozendict({"change": _lines})

    @override
    def body(self):
        back = (
            reverse("control_plane:service", args=[self.named]) if self.changes else reverse("control_plane:services")
        )
        verb = SAVE_CHANGES if self.changes else "Publish"
        return (Form(self.form, verb, cancel=back, fields="control_plane/_site_fields.html"), self._lines())


def _compared(change: AskedChange) -> tuple[Body, ...]:
    warned = (Notice("Check first", each) for each in change.warnings)
    return *warned, Change(compare(dict(change.before or {}), dict(change.after or {}), label=""))


class SitePress(CommandPress):
    """A press of a site's or its server's command, which rests on the run it started."""

    success_url_name = "control_plane:services"
    variants: tuple[str, ...] = ("",)

    @property
    @override
    def runs(self):
        return tuple((self.submits, variant) if variant else self.submits for variant in self.variants)

    @override
    def went_to(self, answer: Mapping[str, Any]) -> str:
        return started(answer) or self.get_success_url()


class SiteAsk(SitePress):
    """One whose page ``asks`` it first, showing what it changes."""

    http_method_names: Sequence[str] = ("get", "post")
    asks = ""
    note = ""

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
        named = {
            name: value for name, value in given.items() if name in command_schema(spec.command_type)["properties"]
        }
        filed = {name: value for name, value in given.items() if name not in named}
        press = PageAction.of(Press(self.submits, dict(self.kwargs), filed, sends=named, confirms=True), primary=True)
        back, said = reverse(self.success_url_name), tuple[Body, ...]()
        try:
            change = self._change(self.kwargs or named)
            back = page_url(change.kind, change.key)
            said = (*_compared(change), *((Cell(self.note),) if self.note else ()))
        except HostRefusal as refused:
            press, said = None, (Notice("Not possible", str(refused)),)
        of = (self.kwargs or named).get("server" if self.kwargs else "hostname", "")
        title = f"Undo the change of {of}?" if named.get("undoes") else self.asks.format(of)
        context = page_context(title, trail=(("Services", reverse("control_plane:services")),))
        return render(
            request, PAGE, {**context, "sections": (Confirm(said, press, safe_next(request, fallback=back)),)}
        )
