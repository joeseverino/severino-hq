"""The identity provider's answer to a sign-in (OIDC_CALLBACK_CLASS)."""

from typing import override

from django.contrib import auth
from django.http import HttpResponseRedirect
from mozilla_django_oidc.views import OIDCAuthenticationCallbackView

from hq.platform.application.request.identity import signed_in

from .oidc import SSO_FAILURE_SESSION_KEY, keep_grant


class HQCallbackView(OIDCAuthenticationCallbackView):
    """The provider's answer to a sign-in.

    One answered while the person is signed in and refused (a group removed, a
    token that does not verify) ends the session the library leaves standing.
    """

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
        return answer

    @override
    def login_failure(self):
        if signed_in(self.request) is not None:
            reason = self.request.session.get(SSO_FAILURE_SESSION_KEY)
            auth.logout(self.request)
            if reason:
                self.request.session[SSO_FAILURE_SESSION_KEY] = reason
        return super().login_failure()
