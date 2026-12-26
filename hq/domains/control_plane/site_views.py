"""Publishing a site: its form, which says the lines it would write in git as
it is filled, and the presses that send a site's lines as they were."""

from collections.abc import Mapping, Sequence
from functools import cached_property
from typing import Any, cast, override

from django import forms
from django.core.validators import RegexValidator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.generic import FormView

from hq.platform.application.action_links import Press
from hq.platform.application.approval_review import compare
from hq.platform.application.approval_subjects import Change as AskedChange
from hq.platform.application.capabilities import command_spec
from hq.platform.application.entity_links import page_url
from hq.platform.application.instances import started
from hq.platform.application.machines import containers_by_host
from hq.platform.application.page_body import Body, Change, Confirm, Empty, Form, Notice, Section
from hq.platform.application.pages import PAGE, PageAction, PageMixin, page_context
from hq.platform.application.record_errors import HostRefusal, RecordNotFound
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next
from hq.platform.application.site_publish import (
    AGAIN,
    APPROVE,
    CHANGE,
    NONE_WAITS,
    PUBLISH,
    REMOVE,
    RETRY,
    REVIEW,
    UNDO,
    PublishCommand,
    RemoveSiteCommand,
    approving,
    changing,
    planned,
    waits_on,
)
from hq.platform.application.site_servers import PLAIN, SiteServer, server_of, site_servers
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress

from .forms import ServiceStartForm
from .names import FULL_HOSTNAME_PATTERN, normalized_hostname
from .provider_adapters.caddy import NOTE, SITE_UPSTREAM

# What a removal names a site by.
SITE_NAMED = ("hostname", "server", "undoes")
# The choice of an app HQ does not see, which asks for its server and port.
OTHER = "other"
HTTPS = 443


def _apps(server: SiteServer) -> dict[str, str]:
    """Each port an app publishes on a server, by the choice that names it,
    but those of what takes its web traffic."""

    running = containers_by_host().get(server.name, ())
    return {
        f"{server.name} {port}": f"{each.name} · {server.name}, port {port}"
        for each in sorted(running, key=lambda each: each.name)
        if HTTPS not in each.ports
        for port in each.ports
    }


# What a phone's keyboard writes for the plain marks a note is kept in.
_PLAINLY = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u2026": "..."}
)


class NoteField(forms.RegexField):
    @override
    def to_python(self, value: Any) -> str:
        return (super().to_python(value) or "").translate(_PLAINLY)


class SiteForm(ServiceStartForm):
    """What an operator says to publish a site, and the command it sends."""

    app = forms.ChoiceField(label="App")
    server = forms.ChoiceField(label="Server", required=False)
    upstream = forms.RegexField(
        SITE_UPSTREAM,
        label="Port",
        required=False,
        error_messages={"invalid": "Enter a port number, like 8080."},
        widget=forms.TextInput(attrs={"placeholder": "8080", "inputmode": "numeric"}),
    )
    snippet = forms.ChoiceField(label="Snippet", help_text="The snippet of the server's Caddyfile that serves it.")
    note = NoteField(
        NOTE,
        label="Note",
        required=False,
        max_length=200,
        help_text="Kept above its line in git.",
        error_messages={"invalid": "Use plain letters, digits and punctuation, with no braces, bar or tilde."},
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        named = RegexValidator(FULL_HOSTNAME_PATTERN, "Enter a hostname, like app.example.com.")
        self.fields["hostname"].validators.append(named)
        servers = site_servers().values()
        apps = [choice for each in servers for choice in _apps(each).items()]
        snippets = sorted(
            {each for server in servers for each in server.snippets}, key=lambda each: (each != PLAIN, each)
        )
        for name, choices in {
            "app": [("", "Choose an app"), *apps, (OTHER, "Another app")],
            "server": [(each.name, each.name) for each in servers],
            "snippet": [(each, each) for each in snippets],
        }.items():
            cast(forms.ChoiceField, self.fields[name]).choices = choices

    @staticmethod
    def holding(name: str, said: Mapping[str, str] = frozendict()) -> dict[str, Any]:
        """What it opens holding for ``name``: its site as it is served, where
        it is, under what a press ``said`` of it, its app by the port it goes to."""

        served = server_of(name)
        site = served.site(name) if served is not None else None
        held: dict[str, Any] = {"hostname": name, "snippet": PLAIN}
        if served is not None and site is not None:
            held |= {
                "server": served.name,
                "upstream": site["upstream"],
                "snippet": site["snippet"],
                "note": site["note"],
            }
        held |= said
        server = site_servers().get(held.get("server", ""))
        if "app" not in held and server is not None and "upstream" in held:
            listed = f"{server.name} {held['upstream']}"
            held["app"] = listed if listed in _apps(server) else OTHER
        return held

    @override
    def clean(self) -> dict[str, Any]:
        said = super().clean() or self.cleaned_data
        if said.get("app") == OTHER and not said.get("upstream") and "upstream" not in self.errors:
            self.add_error("upstream", "Enter the port it listens on.")
        return said

    @property
    def sends(self) -> dict[str, Any]:
        """The command's payload, of a form that is valid."""

        said = self.cleaned_data
        server, _, upstream = said["app"].partition(" ")
        if said["app"] == OTHER:
            server, upstream = said["server"], said["upstream"]
        return {
            **{name: said[name] for name in ("hostname", "snippet", "note")},
            "server": server,
            "upstream": upstream,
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
        return (PUBLISH, (PUBLISH, CHANGE), (PUBLISH, RETRY))

    @override
    def dispatch(self, request, *args, **kwargs):
        """Where no server takes its sites from git, a service starts at its name."""

        if not site_servers():
            return redirect("control_plane:service_start")
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def named(self) -> str:
        return normalized_hostname(self.request.GET.get("hostname", ""))

    @property
    def changes(self) -> bool:
        """Whether it was opened on a site a server serves already."""

        return server_of(self.named) is not None

    @override
    def get_page_title(self):
        return f"Change {self.named}" if self.changes else "Publish a site"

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

        asked = self.form
        if not asked.is_bound:
            asked = SiteForm(self.get_initial())
        if not asked.is_valid():
            return Section("Change", Empty("Nothing to write yet."), asks=True)
        try:
            publish = planned(PublishCommand(**asked.sends))
        except HostRefusal as refused:
            return Section("Change", Notice("Not possible", str(refused)), asks=True)
        shown = compare(
            publish.written(publish.was, publish.dns.was), publish.written(publish.now, publish.dns.said), label=""
        )
        return Section("Change", Change(shown), aside=f"{publish.server.repository} · {publish.server.file}", asks=True)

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
    the run it started: a run's Undo, a failed one's asking again, a server's load."""

    success_url_name = "control_plane:services"
    variants: tuple[str, ...] = ("",)

    @property
    @override
    def runs(self):
        return tuple((self.submits, variant) if variant else self.submits for variant in self.variants)

    @override
    def went_to(self, answer: Mapping[str, Any]) -> str:
        return started(answer) or self.get_success_url()


class SiteConfirm(SitePress):
    """A press whose page shows what it changes, and makes it."""

    http_method_names: Sequence[str] = ("get", "post")

    def asks(self) -> tuple[str, AskedChange]:
        """What the page asks in its title, and what is changed where that is yes."""

        raise NotImplementedError

    def get(self, request: HttpRequest, *_args: Any, **_kwargs: Any) -> HttpResponse:
        sends = {} if self.kwargs else {name: request.GET[name] for name in SITE_NAMED if name in request.GET}
        filed = {name: value for name, value in request.GET.dict().items() if name not in SITE_NAMED}
        press = PageAction.of(Press(self.submits, dict(self.kwargs), filed, sends=sends, confirms=True), primary=True)
        back, title = reverse(self.success_url_name), command_spec(self.submits).label
        said: tuple[Body, ...]
        try:
            title, change = self.asks()
            back = page_url(change.kind, change.key)
            shown = Change(compare(dict(change.before or {}), dict(change.after or {}), label=""))
            said = (*(Notice("Not in git", each) for each in change.warnings), shown)
        except HostRefusal as refused:
            press, said = None, (Notice("Not possible", str(refused)),)
        context = page_context(title, trail=(("Services", reverse("control_plane:services")),))
        return render(
            request, PAGE, {**context, "sections": (Confirm(said, press, safe_next(request, fallback=back)),)}
        )


class SiteRemoveView(SiteConfirm):
    submits = REMOVE
    variants = ("", UNDO, AGAIN)

    @override
    def asks(self) -> tuple[str, AskedChange]:
        sent = {name: self.request.GET.get(name, "") for name in SITE_NAMED}
        change = changing(RemoveSiteCommand(**sent))
        return f"Remove {change.key}?", change


class CaddyfileView(SiteConfirm):
    submits = APPROVE
    variants = ("", REVIEW)

    @override
    def asks(self) -> tuple[str, AskedChange]:
        if (waiting := waits_on(self.kwargs)) is None:
            raise RecordNotFound(NONE_WAITS)
        return f"Approve {self.kwargs['server']}'s Caddyfile?", approving(None, waiting)
