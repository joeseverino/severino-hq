"""A service outside HQ that answers JSON, as its reader's module declares it.

A declaration is made as its module loads, a server's start included, so this
one loads no HTTP library: ``http_read`` brings it with the first read.
"""

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .http_read import UNREACHABLE, fetch
from .labels import capfirst

if TYPE_CHECKING:
    import httpx2

    from .http_read import Hook

logger = logging.getLogger("severino.outside")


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
