"""A page the browser fetches before it is asked for, and what such a fetch may not do.

Every page names one set of speculation rules, prefetching a same-origin link on
press. A speculative request is a guess, so it has no effect: that is held where
HQ already knows an effect happens (docs/Design.md, Moving between pages), and
``SpeculativeRequestTests`` requests every page speculatively.
"""

import json
import re
from collections.abc import Callable
from contextvars import ContextVar
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from django.http import HttpRequest, HttpResponse
from django.urls import get_resolver
from django.urls.resolvers import RoutePattern, URLResolver
from django.utils.cache import patch_vary_headers
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_safe

lazy from hq.platform.application.request.identity import signed_in
lazy from hq.platform.application.routes import reverse, routed
lazy from hq.platform.application.web_writes import scripted

RULES_TYPE = "application/speculationrules+json"

# Links that are not a page to arrive at: a file, another window, a dialog, a
# region or a table answered in place, a part of this page the link controls.
NOT_A_NAVIGATION = (
    "a[download], a[target], a[aria-controls], a[data-modal-open], a[data-fragment-target], "
    "[data-fragment-links] a, a.table-sort-link, .pagination a"
)

# The reasons the request being served was refused, when it is speculative.
_refused: ContextVar[list[str] | None] = ContextVar("speculation_refused", default=None)


class Speculative(RuntimeError):
    """A speculative request reached something that has an effect."""


def purpose(request: HttpRequest) -> str:
    """ "prefetch", "prerender", or "" for a request somebody actually made."""

    sent = request.headers.get("Sec-Purpose", "").lower()
    if "prerender" in sent:
        return "prerender"
    if sent.startswith("prefetch") or request.headers.get("Purpose", "").lower() == "prefetch":
        return "prefetch"
    return ""


def refuse(reason: str) -> None:
    """Called where an effect is about to happen: a speculative request stops here.

    Nothing when the request being served is one somebody made. The refusal is
    recorded as well as raised, so a caller that catches the exception still
    cannot turn the request into an answer.
    """

    reasons = _refused.get()
    if reasons is None:
        return
    reasons.append(reason)
    raise Speculative(f"A speculative request has no effect: {reason}.")


# A browser discards a 503 to a speculative request and navigates normally when
# the link is followed.
def _withheld(reason: str) -> HttpResponse:
    response = HttpResponse(status=503)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Speculation-Refused"] = reason
    return response


def sessionless() -> tuple[str, ...]:
    """Every route that answers without a session, as a URL pattern."""

    return tuple(sorted({route for route, _view in sessionless_views()}))


def sessionless_views() -> tuple[tuple[str, Callable[..., Any]], ...]:
    """Every route that answers without a session, as its URL pattern and its view.

    Read from the URL configuration in force: the routes marked ``login_not_required``.
    """

    return _sessionless(get_resolver())


# Keyed by the resolver ``routed`` walks, which Django makes anew whenever the
# URLconf changes (ROOT_URLCONF, clear_url_caches), so no path that changes it
# can leave this answering for the old one.
@lru_cache(maxsize=1)
def _sessionless(_in_force: URLResolver) -> tuple[tuple[str, Callable[..., Any]], ...]:
    found: list[tuple[str, Callable[..., Any]]] = []
    for each in routed():
        pattern = each.pattern
        if getattr(pattern.callback, "login_required", True):
            continue
        prefix = "".join(str(mount.pattern) for mount in each.mounts if isinstance(mount.pattern, RoutePattern))
        route = str(pattern.pattern) if isinstance(pattern.pattern, RoutePattern) else "*"
        found.append(("/" + re.sub(r"<[^>]+>", "*", prefix + route), pattern.callback))
    return tuple(found)


def rules() -> dict[str, Any]:
    """The one rule set: prefetch a page of HQ's when its link is pressed.

    ``conservative`` is the pointer or the finger going down. A page is then
    fetched while the click completes and shown at once, and never sits
    fetched and unread while the operator changes what it would show.
    """

    return {
        "prefetch": [
            {
                "where": {
                    "and": [
                        {"href_matches": "/*", "relative_to": "document"},
                        {"not": {"href_matches": list(sessionless()), "relative_to": "document"}},
                        {"not": {"selector_matches": NOT_A_NAVIGATION}},
                    ]
                },
                "eagerness": "conservative",
            }
        ]
    }


@require_safe
@cache_control(private=True, max_age=3600)
def rules_document(_request: HttpRequest) -> HttpResponse:
    """The rules, as the document the header points at.

    Behind the session like any page: it names the routes an installation
    mounts, and the browser fetches it same-origin, with the session's cookie.
    """

    return HttpResponse(json.dumps(rules(), separators=(",", ":")), content_type=RULES_TYPE)


def answer(request: HttpRequest, get_response: Callable[[HttpRequest], HttpResponse]) -> HttpResponse:
    """``get_response(request)``, held to having no effect when the request is a guess.

    Called by `RequestContextMiddleware`, around authentication and everything
    after it, so the hold applies whichever of them answers.
    """

    asked = purpose(request)
    # Prefetch only: a prefetched document runs no script, so a prerender is refused whole.
    if asked == "prerender":
        return _withheld("prerender")
    if not asked:
        return _point(request, get_response(request))
    reasons: list[str] = []
    with _refused.set(reasons):
        response = get_response(request)
    if reasons:
        return _withheld(reasons[0])
    target = urlsplit(response.headers.get("Location", ""))
    if target.netloc and target.netloc != request.get_host():
        return _withheld("leaves this origin")
    # One address, two answers: a cache must not hand one out as the other.
    patch_vary_headers(response, ("Sec-Purpose",))
    return response


def before_view(view_func: Any) -> HttpResponse | None:
    """Refuse a speculative request for a route that answers without a session."""

    if _refused.get() is None:
        return None

    if not getattr(view_func, "login_required", True):
        return _withheld("answers without a session")
    return None


def on_exception(exception: Exception) -> HttpResponse | None:
    """A refusal that reached the top of a view is the answer, not an error."""

    return _withheld("has an effect") if isinstance(exception, Speculative) else None


def _point(request: HttpRequest, response: HttpResponse) -> HttpResponse:
    """Name the rules on a page a signed-in person loaded."""

    if (
        request.method == "GET"
        and response.status_code == 200
        and response.headers.get("Content-Type", "").startswith("text/html")
        and signed_in(request) is not None
        and not scripted(request)
    ):
        response.headers["Speculation-Rules"] = f'"{reverse("speculation_rules")}"'
    return response
