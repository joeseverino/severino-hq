"""Publishing a site: its form, which says the lines it would write in git as
it is filled, and the presses that send a site's lines as they were."""

from collections.abc import Mapping
from functools import cached_property
from typing import Any, cast, override

from django import forms
from django.core.validators import RegexValidator
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import FormView

from hq.platform.application.approval_review import compare
from hq.platform.application.front_doors import PLAIN, SIGNED_IN, FrontDoor, door_of, front_doors
from hq.platform.application.instances import started
from hq.platform.application.machines import containers_by_host
from hq.platform.application.page_body import Change, Empty, Form, Notice, Section
from hq.platform.application.pages import PageMixin
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.routes import reverse
from hq.platform.application.site_publish import (
    CHANGE,
    PUBLISH,
    PublishCommand,
    planned,
)
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress

from .forms import ServiceStartForm
from .names import FULL_HOSTNAME_PATTERN, normalized_hostname
from .provider_adapters.caddy import NOTE, SITE_UPSTREAM

# The choice of an app HQ does not see, which asks for its server and port.
OTHER = "other"
HTTPS = 443


def _apps(door: FrontDoor) -> dict[str, str]:
    """What runs on a server with a port, but what takes its web traffic, by
    the choice that names it. Where that is a container it reaches the others
    by name; where none is, its Caddy reaches each at its port."""

    running = containers_by_host().get(door.server, ())
    named = any(HTTPS in each.ports for each in running)
    return {
        f"{door.server} {each.name}:{port}"
        if named
        else f"{door.server} {port}": f"{each.name} · {door.server}, port {port}"
        for each in sorted(running, key=lambda each: each.name)
        if HTTPS not in each.ports
        for port in each.ports[:1]
    }


class SiteForm(ServiceStartForm):
    """What a person says to publish a site, and the command it sends."""

    app = forms.ChoiceField(label="App")
    server = forms.ChoiceField(label="Server", required=False)
    upstream = forms.RegexField(
        SITE_UPSTREAM,
        label="Port",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "8080 or container:8080"}),
    )
    signed_in = forms.BooleanField(label="Require sign-in", required=False)
    note = forms.RegexField(NOTE, label="Note", required=False, max_length=200)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        doors = front_doors().values()
        named = RegexValidator(FULL_HOSTNAME_PATTERN, "Enter a hostname, like app.example.com.")
        self.fields["hostname"].validators.append(named)
        apps = [choice for door in doors for choice in _apps(door).items()]
        app, server = (cast(forms.ChoiceField, self.fields[name]) for name in ("app", "server"))
        app.choices = [("", "Choose an app"), *apps, (OTHER, "Another app")]
        server.choices = [(door.server, door.server) for door in doors]
        if not any(door.signs_in for door in doors):
            del self.fields["signed_in"]

    @staticmethod
    def holding(name: str) -> dict[str, Any]:
        """What it opens holding for ``name``: its site as it is served, where it is."""

        door = door_of(name)
        site = door.site(name) if door is not None else None
        if door is None or site is None:
            return {"hostname": name}
        listed = f"{door.server} {site.upstream}"
        return {
            "hostname": name,
            "app": listed if listed in _apps(door) else OTHER,
            "server": door.server,
            "upstream": site.upstream,
            "signed_in": site.snippet == SIGNED_IN,
            "note": site.note,
        }

    @override
    def clean(self) -> dict[str, Any]:
        said = super().clean() or self.cleaned_data
        if said.get("app") == OTHER and not said.get("upstream") and "upstream" not in self.errors:
            self.add_error("upstream", "Name the port it listens on.")
        return said

    @property
    def sends(self) -> dict[str, Any]:
        """The command's payload, of a form that is valid."""

        said = self.cleaned_data
        server, _, upstream = said["app"].partition(" ")
        if said["app"] == OTHER:
            server, upstream = said["server"], said["upstream"]
        return {
            "hostname": said["hostname"],
            "server": server,
            "upstream": upstream,
            "snippet": SIGNED_IN if said.get("signed_in") else PLAIN,
            "note": said["note"],
        }


class SitePublishView(CapabilityCommandMixin, PageMixin, FormView):
    """The one form that publishes a site or changes it, over the lines it would write."""

    submits = PUBLISH
    form_class = SiteForm
    success_url_name = "control_plane:services"
    page_trail = (("Services", reverse_lazy("control_plane:services")),)

    @property
    @override
    def runs(self):
        return (PUBLISH, (PUBLISH, CHANGE))

    @override
    def dispatch(self, request, *args, **kwargs):
        """Where no server takes its sites from git, a service starts at its name."""

        if not front_doors():
            return redirect("control_plane:service_start")
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def named(self) -> str:
        return normalized_hostname(self.request.GET.get("hostname", ""))

    @property
    def changes(self) -> bool:
        """Whether it was opened on a site a server serves already."""

        return door_of(self.named) is not None

    @override
    def get_page_title(self):
        return f"Change {self.named}" if self.changes else "Publish a service"

    @override
    def get_initial(self):
        return SiteForm.holding(self.named) | self.request.GET.dict()

    @override
    def payload(self, form):
        return form.sends

    @override
    def went_to(self, answer):
        return started(answer) or self.get_success_url()

    def _lines(self) -> Section:
        """What the form as it stands would write, and the file that goes in."""

        asked = self.form
        if not asked.is_bound:
            asked = SiteForm(self.request.GET if "app" in self.request.GET else SiteForm.holding(self.named))
        if not asked.is_valid():
            return Section("Change", Empty("Nothing to write yet."), asks=True)
        try:
            publish = planned(PublishCommand(**asked.sends))
        except HostRefusal as refused:
            return Section("Change", Notice("Not possible", str(refused)), asks=True)
        shown = compare(publish.written(publish.was), publish.written(publish.now), label="")
        return Section("Change", Change(shown), aside=f"{publish.door.repository} · {publish.door.file}", asks=True)

    regions = frozendict({"change": _lines})

    @override
    def body(self):
        back = (
            reverse("control_plane:service", args=[self.named]) if self.changes else reverse("control_plane:services")
        )
        verb = "Change" if self.changes else "Publish"
        return (Form(self.form, verb, cancel=back, fields="control_plane/_site_fields.html"), self._lines())


class SitePress(CommandPress):
    """A control's press of a site's or its server's command, which rests on
    the run it started: a service's Remove, a run's Undo, a failed one's asking
    again, a server's load and its Caddyfile's approval."""

    success_url_name = "control_plane:services"
    variants: tuple[str, ...] = ("",)

    @property
    @override
    def runs(self):
        return tuple((self.submits, variant) if variant else self.submits for variant in self.variants)

    @override
    def went_to(self, answer: Mapping[str, Any]) -> str:
        return started(answer) or self.get_success_url()
