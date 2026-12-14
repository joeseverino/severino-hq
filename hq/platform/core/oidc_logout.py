"""The identity provider's back-channel logout: it signs a person out of HQ the moment it removes them.

Pocket ID posts a logout token (OpenID Connect Back-Channel Logout 1.0) when a
person is signed out there or loses the group HQ's client admits. One naming
a session (`sid`) ends the HQ sessions signed in from it, and any that
recorded none; one naming only the person (`sub`) ends every session of
theirs. It retries only a 408, a 429 or a 5xx, so a token HQ refuses is a 400.
A provider on HQ's own host posts it to the events Worker there instead, which
forwards it whole to ``inbound``, since HQ's network gate admits no container
network; both act on it through ``sessions.end_sessions``.
"""

from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseServerError
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from hq.platform.application.security import internal_principal
from hq.platform.application.sessions import Ended, end_sessions

from .write_bounds import NOTHING, writes


# Exempt from CSRF and a session: the provider's server posts it, and the signed token is its credential,
# so a caller without one is refused before anything is written.
@writes(NOTHING)
@csrf_exempt
@login_not_required
@require_POST
def backchannel_logout(request):
    carried = internal_principal("oidc-backchannel-logout")
    ended = end_sessions(request.POST.get("logout_token", ""), principal=carried).ended
    if ended is Ended.ENDED:
        return HttpResponse(status=200)
    if ended is Ended.REFUSED:
        return HttpResponseBadRequest("The logout token was not accepted.")
    return HttpResponseServerError("The logout could not be completed.")
