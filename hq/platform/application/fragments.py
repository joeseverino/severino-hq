"""A page, or one named part of it, from one definition.

A part (``{% partialdef name inline %}``) is rendered from the same template
and context as its page, so the two cannot drift, and one whose inputs are
known by revision answers a repeated question with 304, composing nothing.
``static/js/fragment.js`` is the other half; the contract is docs/Design.md,
"A read is a fragment".
"""

import hashlib
import re
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from html import unescape
from typing import TYPE_CHECKING, Any, override

from django.http import HttpRequest, HttpResponse, HttpResponseNotModified
from django.template import loader
from django.utils import timezone
from django.utils.cache import patch_vary_headers

HEADER = "X-Fragment"

# A partial's name is a template identifier, and a section's its id; anything else names no part.
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")

# A validator: what the answer was derived from, then the second it stops holding.
# Weak when it comes back, because the compressor weakens what it compresses.
_VALIDATOR = re.compile(r'^(?:W/)?"([0-9a-f]{64})-(\d{1,12})"$')

# An answer with no moment of its own is asked about again within the day.
LONGEST = 24 * 60 * 60

# Markup carries ages a template prints ("5 minutes ago") and belongs to the
# build that rendered it, so a part vouches for itself for a minute at most
# and only to the process that rendered it.
PART_HOLDS = 60
_PROCESS = str(time.time_ns())


# A region's opening tag, and the part it names. A bare `data-fragment`, as
# `html_attributes` draws a live region at its page's own address, is an
# empty value, as HTML reads it.
_REGION = re.compile(r'<[^>]*\sdata-fragment(?:="([^"]*)")?(?=[\s/>])[^>]*>')
_REGION_NAME = re.compile(r'\sdata-fragment-name="([^"]*)"')
# What a press is answered from in place: a notification row's panel (app.js),
# and a link that names the region its answer belongs in.
_OPENED = re.compile(r'\sdata-origin="([^"]+)"')
_LINK = re.compile(r'<a\b[^>]*\shref="([^"]+)"[^>]*\sdata-fragment-target="([^"]+)"')
_ID = re.compile(r'\sid="([^"]*)"')


def regions(page: str, address: str) -> Iterator[tuple[str, str]]:
    """Each region the page at ``address`` fetches into itself, as the address
    and part name the browser asks for; an empty address is the page's own,
    as fragment.js reads it. The page whole at its own address is the page
    handed in, so it is not one. What renders a site ahead of a browser reads them here."""

    for region in _REGION.finditer(page):
        named = _REGION_NAME.search(region.group(0))
        found = unescape(region.group(1) or "") or address, unescape(named.group(1)) if named else ""
        if found != (address, ""):
            yield found


def pressed(page: str) -> Iterator[tuple[str, str]]:
    """Each answer a press on ``page`` places in a region of it, as ``regions`` says one."""

    for opened in _OPENED.findall(page):
        yield unescape(opened), ""
    tags = [found.group(0) for found in _REGION.finditer(page)]
    names = {
        held.group(1): named.group(1)
        for tag in tags
        if (held := _ID.search(tag)) and (named := _REGION_NAME.search(tag))
    }
    for address, region in _LINK.findall(page):
        yield unescape(address).partition("#")[0], unescape(names.get(region, ""))


def requested(request: HttpRequest) -> str:
    """The part this request asks for by name; empty when it asks for the page."""

    name = request.headers.get(HEADER, "")
    return name if _NAME.fullmatch(name) else ""


def template_names(request: HttpRequest, names: list[str]) -> list[str]:
    """``names`` with the requested part of each tried first, then the page."""

    part = requested(request)
    return [f"{name}#{part}" for name in names] + list(names) if part else list(names)


def base(request: HttpRequest, *inputs: object) -> str | None:
    """What an answer is derived from, as one key; None when an input is not known.

    The reader is always part of it: no answer vouches for another person's.
    An unknown input is never read as "unchanged".
    """

    if any(value is None for value in inputs):
        return None
    parts = "|".join(str(value) for value in (*inputs, request.user.pk))
    return hashlib.sha256(parts.encode()).hexdigest()


def presented(request: HttpRequest, derived_from: str | None) -> str | None:
    """The validator the request presented, if it still vouches for the answer.

    It does when the answer would be derived from the same inputs now and the
    moment it stops holding has not come. Anything else is None and the answer
    is composed.
    """

    found = _VALIDATOR.match(request.headers.get("If-None-Match", ""))
    if found is None or derived_from is None or found[1] != derived_from:
        return None
    if timezone.now().timestamp() >= int(found[2]):
        return None
    return found[0]


def standing(derived_from: str | None, until: datetime | None = None, *, longest: int = LONGEST) -> str | None:
    """The validator for an answer just composed from ``derived_from``, shared
    by the header's count and a polled part."""

    if derived_from is None:
        return None
    limit = int(timezone.now().timestamp()) + longest
    return f'"{derived_from}-{min(limit, int(until.timestamp())) if until else limit}"'


def hold(response: HttpResponse, validator: str | None) -> HttpResponse:
    """Let the browser keep ``response`` and ask about it before every reuse."""

    if validator:
        response.headers["ETag"] = validator
        response.headers["Cache-Control"] = "private, no-cache"
    return response


def render(
    request: HttpRequest,
    template_name: str,
    context: Mapping[str, Any] | Callable[[], Mapping[str, Any]] | None = None,
    *,
    status: int = 200,
    revision: object = None,
) -> HttpResponse:
    """The page ``template_name`` draws, or the part of it the request names.

    ``context`` may be a callable, composed only when the answer is. With a
    ``revision`` (whatever moves when the answer would), a request presenting
    the validator of an answer that still stands is answered 304 from the
    revision alone.
    """

    part = requested(request)
    derived_from = None
    if revision is not None and request.method in ("GET", "HEAD"):
        derived_from = base(request, revision, request.get_full_path(), part, _PROCESS)
    still = presented(request, derived_from)
    if still:
        response: HttpResponse = HttpResponseNotModified()
        response.headers["ETag"] = still
    else:
        template = loader.select_template(template_names(request, [template_name]))
        composed = context() if callable(context) else context
        body = template.render(dict(composed or {}), request)
        response = hold(HttpResponse(body, status=status), standing(derived_from, longest=PART_HOLDS))
    patch_vary_headers(response, (HEADER,))
    return response


if TYPE_CHECKING:
    # What the template view it is mixed into answers. Django's own mixin, taken as
    # a base, would leave a view that names a form view first no method order.
    class _TemplateView:
        template_name: str | None

        def get_template_names(self) -> list[str]:
            raise NotImplementedError

        def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
            raise NotImplementedError

else:
    _TemplateView = object


class FragmentMixin(_TemplateView):
    """A template view that answers the page, or the part of it a request names."""

    # The view it is mixed into sets it as it dispatches.
    request: HttpRequest

    @override
    def get_template_names(self) -> list[str]:
        return template_names(self.request, super().get_template_names())

    @override
    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        response = super().render_to_response(context, **response_kwargs)
        # The same address answers two documents; a cache must not confuse them.
        patch_vary_headers(response, (HEADER,))
        return response
