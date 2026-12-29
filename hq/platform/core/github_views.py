"""A person sent to GitHub to authorize HQ's GitHub App, and back.

OAuth 2.0's authorization code flow with S256 PKCE. The state and the verifier
are the person's own session's, made at the press and spent by the first
answer, so an answer nobody here asked for, or one replayed, connects nothing.
"""

from typing import TypedDict, override

from django.contrib import messages
from django.forms import BaseForm, Form
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.crypto import constant_time_compare, get_random_string
from django.utils.text import Truncator
from django.views import View
from mozilla_django_oidc.utils import absolutify, generate_code_challenge

from hq.platform.application.capabilities import run_capability
from hq.platform.application.github_account import CONNECT, client_id, missing_step
from hq.platform.application.labels import say
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_errors import Refused
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.url_query import with_query

from . import speculation
from .oidc_views import sent_out
from .web_refusals import say_refused
from .writes import CommandPress

AUTHORIZE = "https://github.com/login/oauth/authorize"
_SESSION_KEY = "github_authorization"


class _Asked(TypedDict):
    state: str
    verifier: str


def _callback(request: HttpRequest) -> str:
    return absolutify(request, reverse("github_callback"))


def _why_not(error: str, callback: str) -> str:
    """What GitHub's ``error`` means for the person, and what to do.

    https://docs.github.com/en/apps/oauth-apps/maintaining-oauth-apps/troubleshooting-authorization-request-errors
    """

    if error == "redirect_uri_mismatch":
        return f"GitHub does not list HQ's address. Add {callback} as a redirect URI in the App's settings on GitHub, then press Connect again."
    if error == "application_suspended":
        return "GitHub suspended HQ's App, so nobody can connect. Ask GitHub Support to restore it, then press Connect again."
    said = (
        say(t"GitHub did not connect your account: {Quoted(Truncator(error).chars(80))}.")
        if error
        else "GitHub did not connect your account."
    )
    return f"{said} Press Connect again."


class GitHubConnectView(CommandPress):
    """The press that sends a person to GitHub, whose answer runs the command."""

    submits = CONNECT
    success_url_name = "connection"
    # GitHub's answer holds what the command takes, so the press posts none of it.
    form_class = Form

    @override
    def form_valid(self, form: BaseForm) -> HttpResponse:
        request = self.request
        web_principal(request.user).require(Capability.CONNECT_ACCOUNT)
        if missing := missing_step():
            return self._refuse(form, Refused(missing))
        # 64 characters, within the 43 to 128 RFC 7636 asks of a verifier.
        kept: _Asked = {"state": get_random_string(43), "verifier": get_random_string(64)}
        request.session[_SESSION_KEY] = kept
        asks = {
            "client_id": client_id(),
            "redirect_uri": _callback(request),
            "state": kept["state"],
            "code_challenge": generate_code_challenge(kept["verifier"], "S256"),
            "code_challenge_method": "S256",
            # What has GitHub give a grant that expires and renews.
            "scope": "offline_access",
        }
        return sent_out(request, with_query(AUTHORIZE, asks))


class GitHubCallbackView(View):
    """GitHub's answer, which hands its code to the controller."""

    http_method_names = ("get",)

    def get(self, request: HttpRequest) -> HttpResponse:
        speculation.refuse("it spends the state an authorization was asked with")
        kept: _Asked | None = request.session.pop(_SESSION_KEY, None)
        code = request.GET.get("code", "")
        if kept is None or not constant_time_compare(request.GET.get("state", ""), kept["state"]):
            messages.error(
                request,
                "HQ was not waiting for that answer from GitHub, so it changed nothing. If you are not connected, press Connect again.",
            )
        elif code:
            sent = {"code": code, "verifier": kept["verifier"], "redirect_uri": _callback(request)}
            # The state names this one answer, as a form's retry key names its post.
            ran = run_capability(
                CONNECT, sent, principal=web_principal(request.user), idempotency_key=f"web:{kept['state']}"
            )
            if isinstance(ran, Refused):
                say_refused(request, ran)
        # GitHub's word for a person who chose Cancel.
        elif (error := request.GET.get("error", "")) != "access_denied":
            messages.error(request, _why_not(error, _callback(request)))
        return redirect("connection")
