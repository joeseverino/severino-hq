"""Where a press that needed a passkey is finished, or tried again."""

from typing import override
from urllib.parse import urlsplit

from django import forms
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application import passkey
from hq.platform.application.domains import page_name
from hq.platform.application.page_body import Form
from hq.platform.application.pages import Crumb, PageMixin
from hq.platform.application.routes import routed_to
from hq.platform.application.tables import Cell
from hq.platform.application.web_writes import RETRY_KEY_FIELD


class KeptForm(forms.Form):
    """A kept press as it was first posted, under its own retry key, so it acts once."""

    def __init__(self, press: passkey.KeptPress) -> None:
        super().__init__(initial=press["fields"])
        self.retry_key = "".join(press["fields"].get(RETRY_KEY_FIELD, ())[-1:])
        # Required, so none is said to have been drawn holding a value (``drawn_holding``).
        self.fields = {
            name: forms.Field(widget=forms.MultipleHiddenInput) for name in press["fields"] if name != RETRY_KEY_FIELD
        }


class PasskeyView(PageMixin, TemplateView):
    """The press the session keeps, as a form that sends it again where it was
    first sent: on its own once the passkey was used (app.js), else to be
    asked for it again."""

    # Where it hangs while the page it was pressed on is not known; else from that one.
    page_trail = (("Dashboard", reverse_lazy("dashboard")),)
    press: passkey.KeptPress

    @override
    def get(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        if (press := passkey.held(request)) is None:
            return redirect("dashboard")
        self.press = press
        return super().get(request, *args, **kwargs)

    @override
    def get_page_title(self) -> str:
        return self.press["act"]

    @override
    def get_page_trail(self) -> tuple[Crumb, ...]:
        back = self.press["back"]
        found = routed_to(urlsplit(back).path)
        if found is None:
            return ()
        if name := page_name(found.route):
            return ((name, back),)
        # A record's page names itself once it is drawn, so its own trail stands for it.
        page = getattr(found.view, "view_class", None)
        return page.hangs_from() if page is not None and issubclass(page, PageMixin) else ()

    @override
    def body(self) -> tuple[Form]:
        press = self.press
        used = press["passkey_at"] is not None
        return (
            Form(
                KeptForm(press),
                "Continue" if used else "Use your passkey",
                cancel=press["back"],
                action=press["address"],
                holds=(Cell("Passkey confirmed." if used else "Nothing was changed. This needs your passkey."),),
                hook="data-passkey-used" if used else "",
            ),
        )
