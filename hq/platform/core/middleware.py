"""
Middleware for Severino HQ.

- LoginRequiredMiddleware: every view requires a session unless it is marked
  ``@login_not_required``, and a page the capability it reads under.
"""

import logging
from contextlib import AbstractContextManager
from heapq import nlargest
from time import monotonic
from typing import override

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import middleware as auth_middleware
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.template.response import SimpleTemplateResponse
from django.urls import Resolver404, resolve

from hq.platform.application.arrivals import ARRIVALS, note as note_arrival
from hq.platform.application.cadence import note_activity
from hq.platform.application.demo import DEMO_SESSION_KEY
from hq.platform.application.request import context as request_context
from hq.platform.core import doorway, live, speculation, tracing
from hq.platform.core.demo_mode import demo_scope
from hq.platform.core.outbound import serving
from hq.platform.core.write_bounds import NOTHING, writes
lazy from hq.platform.application import automation_adoption, derivations, derived_flight, derived_store, fragments
lazy from hq.platform.application.pages import authorizes_itself, page_refusal
lazy from hq.platform.application.passkey import PressWaits
lazy from hq.platform.application.projection import projection_scope, shared_until_written
lazy from hq.platform.application.request.identity import signed_in
lazy from hq.platform.application.routes import urlconf_in_force
lazy from hq.platform.application.security import API_INTERFACE, API_NAMESPACE, WEB_INTERFACE, safe_next
lazy from hq.platform.application.web_writes import scripted

lazy from .oidc_views import ask_passkey

_request_logger = logging.getLogger("severino.request")


@writes(NOTHING)
class DemoModeMiddleware:
    """Enter the substituting scope for a request whose session asked for it.

    Middleware, so the substitution is in force while the view decides every
    number, not only while the page renders. Session-scoped, so the flag never
    leaves the browser that set it: it cannot follow an operator to a second
    device, reach the API or the MCP, or be left switched on for somebody else.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # An anonymous request never carries the flag: the sign-in page has
        # nothing to substitute, and a flag that survives sign-out belongs to nobody.
        showing = bool(signed_in(request) is not None and request.session.get(DEMO_SESSION_KEY))
        request.showing_demo = showing
        # A saved copy is drawn from an example estate, which holds nothing of anybody's.
        with demo_scope(showing and not settings.SEVERINO_RENDERED_COPY):
            return self.get_response(request)


def _is_health_probe(request) -> bool:
    """Whether this request is a probe rather than a caller.

    One definition, used by both the activity heartbeat and the access log, so the
    two cannot disagree about what counts as traffic.
    """

    return request.path.startswith("/health/")


# A request slower than this is logged as a warning, so it is found without
# reading every line. Pages answer in a tenth of it (`mise run perf`).
SLOW_REQUEST_MS = 1000

# How many derivations a response's ``Server-Timing`` names. A reverse proxy
# answers 502 for a page whose headers outgrow its buffer, 4 KB in nginx, and a
# page that derives everything anew derives dozens.
TIMED_DERIVATIONS = 10


# The operation of a request no route answers.
UNROUTED = "unrouted"


def _timing(found: tuple[str, str, float | None]) -> str:
    """One ``Server-Timing`` metric: a derivation's name, and its time where it ran."""

    kind, name, milliseconds = found
    return f'{kind};desc="{name}"' + ("" if milliseconds is None else f";dur={round(milliseconds, 2)}")


def _derived(found: list[tuple[str, str, float | None]]) -> dict[str, list[str]]:
    """What a request derived (``ran``), ``awaited`` and was served while
    ``refreshing``: each kind's derivations by name, never what one was asked or answered."""

    named: dict[str, dict[str, None]] = {}
    for kind, name, _milliseconds in found:
        named.setdefault(kind, {})[name] = None
    return {kind: list(names) for kind, names in named.items()}


def request_operation(path: str, *, operation_id: str) -> AbstractContextManager[None]:
    """A request for ``path`` as one operation: through the machine API or the
    web, named by the route it resolves to, under ``operation_id``, by whoever
    it has signed in when each row is written."""

    try:
        route = resolve(path)
    except Resolver404:
        route = None
    return doorway.opened(
        interface=API_INTERFACE if route is not None and API_NAMESPACE in route.app_names else WEB_INTERFACE,
        operation=(route.view_name or route.route) if route is not None else UNROUTED,
        operation_id=operation_id,
    )


@writes(ARRIVALS)
class RequestContextMiddleware:
    """Attach a server-generated correlation ID, the operation every audit row
    of the request belongs to, the time taken, and one bounded access log."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with tracing.trace(
            f"{request.method} {request.path}", **{"http.request.method": request.method, "url.path": request.path}
        ) as request_id:
            request.request_id = request_id
            return self._answer(request, request_id)

    def _answer(self, request, request_id):
        # How often the controller sweeps depends on whether anybody is here
        # (`application.cadence`). A probe is not anybody: counting
        # it would hold the active cadence open for as long as the container is
        # healthy.
        if not _is_health_probe(request):
            note_activity()
            note_arrival(request)
        started = monotonic()
        # Taken before anything is read, so a page's stream hears every
        # change its reads could have missed (``core.live``).
        request.live_seen = live.now()
        # What Django resolves the address and every link of its answer by.
        request.urlconf = urlconf_in_force()
        with (
            request_context.bind(request),
            request_operation(request.path_info, operation_id=request_id),
        ):
            # Everything a request does is held to answering from what HQ
            # holds: see `core.outbound`.
            # A page fetched on a guess is further held to having no effect:
            # see `core.speculation`.
            # The keeper's pass gives way until the answer is made: a body that
            # streams (`core.live`) is sent after this returns.
            # What it derives is stored in one transaction, once the answer is made.
            with (
                serving(request),
                derived_flight.for_a_request(),
                derived_store.together(),
                derived_flight.timed() as derived,
            ):
                response = speculation.answer(request, self.get_response)
            # Django has settings for the other browser-boundary headers but
            # not these three. HQ uses none of these APIs, and an operator
            # console holding provider credentials has no reason to leave them
            # available to anything that manages to run in the page.
            response.setdefault(
                "Permissions-Policy",
                "geolocation=(), microphone=(), camera=(), usb=(), payment=()",
            )
            # Nothing here is meant to be read by another origin. Django's
            # default opener policy already isolates the browsing context;
            # this is the other half: another site cannot pull a page, an
            # export or a receipt into its own document as a subresource, so a
            # cross-origin read cannot be laundered through an <img> or a
            # <script> tag and measured.
            response.setdefault("Cross-Origin-Resource-Policy", "same-origin")
            # Where `report-to` in the policy resolves to. Named `csp` because
            # that is the group the policy references; the endpoint is on this
            # origin, so a report never leaves the tailnet.
            response.setdefault(
                "Reporting-Endpoints",
                f'csp="{settings.SEVERINO_CSP_REPORT_PATH}"',
            )
            duration_ms = round((monotonic() - started) * 1000, 2)
            # The application's own time, where the operator is already
            # looking: the browser's network panel shows it beside the request.
            # Beside it, the longest of what the request derived, waited for and
            # was served while refreshed (``derived_flight``).
            longest = nlargest(TIMED_DERIVATIONS, derived, key=lambda found: found[2] or 0.0)
            response["Server-Timing"] = ", ".join((f"app;dur={duration_ms}", *map(_timing, longest)))
            tracing.note(**{"http.response.status_code": response.status_code})
            slow = duration_ms >= SLOW_REQUEST_MS
            if slow or not _is_health_probe(request) or response.status_code >= 500:
                _request_logger.log(
                    logging.WARNING if slow else logging.INFO,
                    "slow request" if slow else "request completed",
                    extra={
                        "event": "http.request",
                        "method": request.method,
                        "path": request.path,
                        "status": response.status_code,
                        "duration_ms": duration_ms,
                        **(_derived(derived) if slow else {}),
                        **({"own_visit": True} if derived_flight.behind() else {}),
                    },
                )
            return response

    def process_view(self, _request, view_func, _view_args, _view_kwargs):
        return speculation.before_view(view_func)

    def process_exception(self, _request, exception):
        return speculation.on_exception(exception)


@writes(NOTHING)
class LoginRequiredMiddleware(auth_middleware.LoginRequiredMiddleware):
    """Django's sign-in gate: every view needs a session unless it is marked
    ``@login_not_required`` where it is defined.

    A page's script is answered 401, on which it opens its page again
    (``hqFetch``), whose own redirect signs the person in and returns; an
    extension's routes that carry their own authentication answer it too. A form
    sent plainly is told nothing was saved, and returns to the page it was on.
    A page's capability (``pages.page_refusal``) is checked here too, the one
    place every routed view passes through. A press that needs a passkey is
    sent on to it here too.
    """

    def process_exception(self, request, exception):
        return ask_passkey(request, exception) if isinstance(exception, PressWaits) else None

    @override
    def process_view(self, request, view_func, view_args, view_kwargs):
        if authorizes_itself(view_func):
            return None
        redirected = super().process_view(request, view_func, view_args, view_kwargs)
        if redirected is not None:
            # A script cannot follow a sign-in to another origin.
            if scripted(request):
                return HttpResponse(status=401)
            if request.method != "POST":
                return redirected
            messages.error(request, "You were signed out. Nothing was saved.")
            # The address a form posts to may answer no GET.
            return redirect_to_login(
                safe_next(request, fallback=request.get_full_path(), given=request.headers.get("Referer", ""))
            )
        refusal = page_refusal(request.user, view_func, view_kwargs)
        if refusal is not None:
            # Django's own 403 page, which names no capability and shows nothing of the page's.
            raise PermissionDenied(refusal.said)
        return None


@writes(NOTHING)
class ProjectionMiddleware:
    """One read projection per request, a page's seeded with where it arrived.

    Every composer on a GET shares one machine catalog, one relation graph and
    one set of readings, and knows the address and port HQ was reached on. A
    write shares its reads only until it writes (``shared_until_written``), so
    it never reads a value it has just changed.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Every request, a write's included, is served from the procedures
        # adopted now, whichever process adopted them.
        with automation_adoption.served():
            return self._served(request)

    def _served(self, request):
        if request.method in ("GET", "HEAD"):
            page = derivations.page_seed(f"{request.get_full_path()}#{fragments.requested(request)}")
            scope = projection_scope(seed=page)
        else:
            scope = shared_until_written()
        with scope:
            response = self.get_response(request)
            # A template response renders after the view returns; inside the scope.
            if isinstance(response, SimpleTemplateResponse) and not response.is_rendered:
                response.render()
            return response
