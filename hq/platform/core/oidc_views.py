"""The identity provider's answer to a sign-in or a renewal (OIDC_CALLBACK_CLASS)."""

from typing import override

from django.contrib import auth
from django.http import HttpResponseRedirect
from mozilla_django_oidc.views import OIDCAuthenticationCallbackView

from hq.platform.application.request.identity import signed_in

from .oidc import SSO_FAILURE_SESSION_KEY


class HQCallbackView(OIDCAuthenticationCallbackView):
    """The provider's answer to a sign-in or renewal, ending the session it refuses.

    A renewal runs while the person is signed in, and the library leaves their
    session standing when HQ refuses its answer (a group removed, a token that
    does not verify), until it expires. Ended here, so a refusal takes effect
    at the renewal that met it.
    """

    @override
    def get(self, request):
        # An answer to a sign-in this session holds no state for: one already
        # answered, or one a side-by-side write dropped. Nothing in it is used;
        # the page it was for asks again, renewing or signing in as it needs.
        state = request.GET.get("state")
        if "code" in request.GET and state not in request.session.get("oidc_states", {}):
            return HttpResponseRedirect(self.success_url)
        return super().get(request)

    @override
    def login_failure(self):
        # Only once the provider's answer was taken up, so a link to the callback signs nobody out.
        if "user" in self.__dict__ and signed_in(self.request) is not None:
            reason = self.request.session.get(SSO_FAILURE_SESSION_KEY)
            auth.logout(self.request)
            if reason:
                self.request.session[SSO_FAILURE_SESSION_KEY] = reason
        return super().login_failure()
