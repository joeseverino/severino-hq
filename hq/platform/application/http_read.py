"""One bounded read over HTTP, as each of HQ's outside readers makes it:
``fetch`` for bytes, an ``OutsideService`` for JSON.

httpx2 follows a redirect only when asked, and on one it follows it drops
``Authorization`` once the origin changes. A reader whose rule for a redirect
is stricter (a public address only, one origin only), or whose credential is
another header, holds it in an event hook (``redirect_target``).
"""

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx2

from hq.platform.core import source

from .labels import capfirst

logger = logging.getLogger("severino.outside")

# What a read that never got an answer raises. httpx2 maps a socket's own
# errors to its own; OSError stays for a system error raised beneath it.
UNREACHABLE = (httpx2.HTTPError, httpx2.InvalidURL, httpx2.StreamError, OSError)

Hook = Callable[..., None]

# Who every outside read says is asking, with where to find out more. An HTTP
# library's default signature is refused by some (Cloudflare's browser
# integrity check), and GitHub's API refuses a request with none.
USER_AGENT = f"Severino-HQ (+{source.REPOSITORY})"


def at_most(chunks: Iterator[bytes], limit: int) -> bytes:
    """The body's first ``limit`` bytes, reading no further than it takes."""

    body = b""
    for chunk in chunks:
        body += chunk
        if len(body) >= limit:
            return body[:limit]
    return body


def redirect_target(response: httpx2.Response) -> httpx2.URL | None:
    """Where ``response`` redirects to, for a response hook to judge before
    httpx2 follows it, or None when it is not a redirect."""

    if not response.has_redirect_location:
        return None
    return response.url.join(response.headers["Location"])


def fetch(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float | httpx2.Timeout,
    limit: int,
    content: bytes | None = None,
    follow_redirects: bool = False,
    on_request: tuple[Hook, ...] = (),
    on_response: tuple[Hook, ...] = (),
) -> tuple[httpx2.Response, bytes]:
    """The answer to one request, and at most ``limit + 1`` bytes of its body,
    so a caller can tell an answer that ran past ``limit``. Raises one of
    ``UNREACHABLE`` when nothing answered, and whatever a hook raises."""

    sent = {**(headers or {}), "User-Agent": USER_AGENT}
    hooks = {"request": list(on_request), "response": list(on_response)}
    with (
        httpx2.Client(timeout=timeout, follow_redirects=follow_redirects, event_hooks=hooks) as client,
        client.stream(method, url, headers=sent, content=content) as response,
    ):
        body = b"" if method == "HEAD" else at_most(response.iter_bytes(), limit + 1)
    return response, body


@dataclass(frozen=True, slots=True)
class Answer:
    """What a service answered, its status still for the reader to judge."""

    service: OutsideService
    response: httpx2.Response
    body: bytes
    limit: int

    def json(self) -> Any:
        """The answer decoded, or the service's error where it ran past its limit or is not JSON."""

        if len(self.body) > self.limit:
            raise self.service.refused("was too large.")
        try:
            return json.loads(self.body)
        except ValueError as exc:
            raise self.service.refused("was not JSON.") from exc

    def json_object(self) -> dict[str, Any]:
        found = self.json()
        if not isinstance(found, dict):
            raise self.service.refused("was not a JSON object.")
        return found


@dataclass(frozen=True, slots=True)
class OutsideService:
    """A service HQ reads JSON from: its name as a sentence says it, and the
    error its reader raises, given that sentence."""

    name: str
    error: type[Exception]

    def refused(self, why: str) -> Exception:
        return self.error(f"{capfirst(self.name)}'s answer {why}")

    def ask(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Mapping[str, str] | None = None,
        timeout: float,
        limit: int,
        content: bytes | None = None,
        follow_redirects: bool = False,
        on_request: tuple[Hook, ...] = (),
        on_response: tuple[Hook, ...] = (),
    ) -> Answer:
        """Its answer to one request, read little further than ``limit``, or its error where nothing answered."""

        try:
            response, body = fetch(
                method,
                url,
                headers=headers,
                timeout=timeout,
                limit=limit,
                content=content,
                follow_redirects=follow_redirects,
                on_request=on_request,
                on_response=on_response,
            )
        except UNREACHABLE as exc:
            # The failure's kind alone, here and in a traceback: httpx2 quotes a header it cannot send, credential and all.
            logger.warning("Could not reach %s: %s", self.name, type(exc).__name__)
            raise self.error(f"Could not reach {self.name}.") from None
        return Answer(self, response, body, limit)
