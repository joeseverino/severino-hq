"""The identity provider's answer to a sign-in (OIDC_CALLBACK_CLASS)."""

from typing import override
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import auth
from django.http import HttpResponse, HttpResponseRedirect, QueryDict
from mozilla_django_oidc.views import OIDCAuthenticationCallbackView, OIDCAuthenticationRequestView

from hq.platform.application import passkey
from hq.platform.application.action_links import Press
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_forms import switched
from hq.platform.application.labels import capfirst
from hq.platform.application.request.identity import signed_in
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next
from hq.platform.application.web_writes import scripted

from .oidc import SSO_FAILURE_SESSION_KEY, keep_grant


class PasskeyRequestView(OIDCAuthenticationRequestView):
    """A sign-in the provider asks the passkey for whatever session it holds,
    and says when it was used (OpenID Connect Core, ``max_age``)."""

    @override
    def get_extra_params(self, request):
        return {**super().get_extra_params(request), "prompt": "login", "max_age": "0"}


def _act(press: passkey.PressWaits) -> str:
    """What ``press`` does and to what, as a control's press is said (``Press.wanted``), its record by name."""

    spec = command_spec(press.name)
    called = ""
    if spec.target is not None and press.target is not None:
        record = spec.target.drawn(press.target)
        called = str(press.target) if record is None else spec.target.name_of(record)
    return capfirst(Press(press.name, called, variant=switched(spec, press.payload)).wanted)


def sent_out(request, address: str) -> HttpResponse:
    """The answer that takes a press's person to ``address`` elsewhere: a
    page's script is told where to go, since it cannot follow a redirect to
    another origin."""

    if scripted(request):
        return HttpResponse(status=401, headers={"Location": address})
    return HttpResponseRedirect(address)


def ask_passkey(request, press: passkey.PressWaits) -> HttpResponse:
    """Keep ``press``, made on ``request``, and send its person to the
    provider for their passkey."""

    provider = PasskeyRequestView().get(request).url
    page = safe_next(request, fallback=reverse("dashboard"), given=request.headers.get("Referer", ""))
    browser = passkey.keep(
        request, _act(press), state=QueryDict(urlsplit(provider).query)["state"], back=safe_next(request, fallback=page)
    )
    answer = sent_out(request, provider)
    # Lax, since the provider's answer comes from its own origin.
    answer.set_cookie(
        passkey.COOKIE,
        browser,
        max_age=passkey.LIFETIME,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )
    return answer


class HQCallbackView(OIDCAuthenticationCallbackView):
    """The provider's answer to a sign-in.

    One answered while the person is signed in and refused (a group removed, a
    token that does not verify) ends the session the library leaves standing.
    One to a press that needs a passkey goes to the page that finishes it.
    """

    @property
    @override
    def success_url(self):
        press = passkey.held(self.request)
        kept = press is not None and press["state"] == self.request.GET.get("state")
        return reverse("passkey") if kept else super().success_url

    @override
    def get(self, request):
        # An answer to a sign-in this session holds no state for: one already
        # answered, one a side-by-side write dropped, or a link anyone wrote.
        # Nothing in it is used; the page it was for asks again, signing in if
        # it needs to.
        states, state = request.session.get("oidc_states", {}), request.GET.get("state")
        if state not in states:
            return HttpResponseRedirect(self.success_url)
        # One the person cancelled while signed in: the library would sign them
        # out, but a session the provider refuses is ended by its renewal.
        if request.GET.get("error") and signed_in(request) is not None:
            del states[state]
            request.session.modified = True
            return HttpResponseRedirect(self.success_url)
        return super().get(request)

    @override
    def login_success(self):
        answer = super().login_success()
        keep_grant(self.request)
        passkey.prove(self.request, state=self.request.GET["state"], auth_time=getattr(self.request, "auth_time", None))
        return answer

    @override
    def login_failure(self):
        if signed_in(self.request) is not None:
            reason = self.request.session.get(SSO_FAILURE_SESSION_KEY)
            auth.logout(self.request)
            if reason:
                self.request.session[SSO_FAILURE_SESSION_KEY] = reason
        return super().login_failure()
