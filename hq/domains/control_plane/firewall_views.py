"""A path of a machine's firewall added, changed or removed: the form, which
offers what the machine's list gives a name to and shows what would change as
it is filled, and the page a removal is made from."""

from functools import cached_property
from typing import Any, override

from django import forms
from django.http import Http404
from django.urls import reverse_lazy

from hq.platform.application.action_links import Press
from hq.platform.application.change_flow import UNDO
from hq.platform.application.command_forms import command_fields
from hq.platform.application.firewall_change import (
    REMOVE,
    SET,
    SetPathCommand,
    asked,
    changing,
    key_of,
    list_file,
    path_of,
    seen,
    the_list,
)
from hq.platform.application.labels import capfirst
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.record_errors import HostRefusal
from hq.platform.application.routes import reverse
from hq.platform.application.service_context import work_changes
from hq.platform.application.site_servers import commits_link

from .change_views import AskedPress, ChangeForm

_PROTOCOLS = (("tcp", "TCP"), ("udp", "UDP"), ("tcp udp", "TCP and UDP"))


class PathForm(forms.Form):
    """What an operator says of one path, by the names its machine's list has."""

    def __init__(self, *args: Any, held: Any, at: dict[str, str], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.at = at
        said = command_fields(SetPathCommand, "source", "target", "reason", "ports")
        names = sorted(held.get("names", ()), key=lambda each: (not each["app"], each["name"]))

        def offered(field: str, leads: str) -> forms.ChoiceField:
            choices = [(each["name"], capfirst(each["said"]) or each["name"]) for each in names if each[leads]]
            return forms.ChoiceField(label=said[field].label, choices=[("", "Choose"), *choices])

        self.fields |= {
            "source": offered("source", "asks"),
            "target": offered("target", "opens"),
            "ports": said["ports"],
            "protocols": forms.ChoiceField(label="Protocol", choices=_PROTOCOLS),
            "reason": said["reason"],
        }
        self.fields["ports"].required, self.fields["ports"].initial = False, None
        self.fields["ports"].widget = forms.TextInput(attrs={"inputmode": "numeric", "placeholder": "App default"})

    @property
    def sends(self) -> dict[str, Any]:
        """The command's values, of a form that is valid."""

        said = self.cleaned_data
        return {**said, **self.at, "protocols": said["protocols"].split(), "ports": said["ports"] or []}


class _OfMachine(PageMixin):
    """A page about one machine's firewall, back on the machine once it is done."""

    # The view it is mixed into sets it as it dispatches.
    kwargs: dict[str, Any]
    page_trail = (("Machines", reverse_lazy("control_plane:machines")),)
    variants: tuple[str, ...] = ("", UNDO)

    def home(self) -> str:
        return reverse("control_plane:machine", args=[self.kwargs["server"]])

    @override
    def get_page_trail(self):
        return (*self.page_trail, (self.kwargs["server"], self.home()))


class FirewallPathView(_OfMachine, ChangeForm):
    """The one form that adds a path or changes one. Its address holds what
    each field opens with where a press says it."""

    submits = SET
    form_class = PathForm
    changing = staticmethod(changing)

    @cached_property
    def held(self) -> Any:
        """The machine's list, and the path it names, None for one to add."""

        name = self.kwargs.get("name", "")
        try:
            *_, held = the_list(self.kwargs["server"])
            # A path its list holds no more is added again, where the address says what it was.
            adds = not name or ("source" in self.request.GET and all(each["name"] != name for each in held["paths"]))
            return held, None if adds else path_of(held, name)
        except HostRefusal as absent:
            raise Http404("No such path.") from absent

    @property
    @override
    def edits(self):
        return self.kwargs["name"] if self.held[1] else ""

    @override
    def get_page_title(self):
        return super().get_page_title() if self.edits else f"Add {self.kwargs.get('name') or 'a path'}"

    @override
    def get_page_actions(self):
        if not self.edits:
            return ()
        return (PageAction.of(Press(REMOVE, {"server": self.kwargs["server"], "name": self.edits})),)

    @override
    def get_form_kwargs(self):
        return super().get_form_kwargs() | {"held": self.held[0], "at": self.kwargs}

    @override
    def get_initial(self):
        held, path = self.held
        return {**(asked(held, seen(path)) if path else {"protocols": "tcp"}), **self.request.GET.dict()}

    @override
    def body(self):
        """The form, then what was last done to the path it changes."""

        if not self.edits:
            return super().body()
        machine, repository, _held = the_list(self.kwargs["server"])
        commits = commits_link(repository, list_file(self.kwargs["server"]))
        return (*super().body(), work_changes((), key_of(machine, self.edits), commits=commits))


class PathPress(_OfMachine, AskedPress):
    """The removal of a path, from a page that shows what goes."""

    of = "name"
    asks = "Remove {}?"
