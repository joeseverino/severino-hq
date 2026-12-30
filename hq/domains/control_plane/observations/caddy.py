"""What a server's Caddy configuration is read as."""

import re
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Final, NotRequired, TypedDict

from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.json_schemas import LEFT_OUT

from .contract import ObservationRecord, ObservationSpec, ProxyCertificate
from .join_keys import Hostname, Upstream

# A Caddy placeholder: text Caddy replaces while it handles each request.
_PLACEHOLDER = re.compile(r"\{[^{}\s]+\}")


def decided_per_request(upstream: Any) -> bool:
    """Whether an upstream is a placeholder Caddy fills in for each request.

    Such an upstream names no machine, container or port of its own, so it is
    never an address to resolve or locate.
    """

    return bool(_PLACEHOLDER.search(str(upstream or "")))


class CaddySite(TypedDict):
    """One site of a server's Caddy as its line in git holds it."""

    name: str
    snippet: str
    upstream: str
    note: str
    """The comment directly above its line; empty for none."""


class CaddyFiles(TypedDict):
    """One thing of each of a server's Caddy files, the name git gives its
    content or its text; empty for a file that is not there."""

    caddyfile: str
    shared: NotRequired[Annotated[str, LEFT_OUT]]
    """The ``shared.caddy`` its Caddyfile imports, left out where it imports none."""
    sites: str


class CaddyFault(TypedDict):
    """Why a server's files could not be used, and the line that is why."""

    said: str
    file: str
    """The file of the server's folder it is in; empty where no line is why."""
    line: int


class CaddyServerRecord(ObservationRecord):
    """A server whose Caddy HQ manages, as its receiver says it."""

    connection_ref: str
    running: bool
    # The git blob of each file installed there; None while a load of them is
    # not judged, or from a receiver that does not say.
    installed: CaddyFiles | None = None
    # What to do about a receiver older than the controller needs; "" for one that is not.
    outdated: str = ""
    # The same, where its files are on a git host other than GitHub, which needs a newer one.
    outdated_elsewhere: str = ""


class CaddyRouteRecord(ObservationRecord):
    """One hostname a server's Caddy answers for."""

    connection_ref: str
    domain: Hostname
    # The one address the route forwards to, a placeholder kept as Caddy holds
    # it; empty when Caddy answers itself or forwards to several.
    upstream: str = ""
    # Whether that is the host each request names.
    to_requested_host: bool = False
    # The addresses it asks who is signed in, before the app.
    sign_ins: tuple[str, ...] = ()
    # Each address it forwards to where there is more than one, so none is the app.
    several: tuple[str, ...] = ()
    # What it is served with, or why that could not be read.
    certificate: ProxyCertificate | None = None
    certificate_unread: str = ""
    # Whether the read before said that of it too: HQ's, set as it keeps the record (``unread_again``).
    unread_again: SkipJsonSchema[bool] = False
    # Whether its site answered a request made as this was read; None where it
    # was not asked, or where what came back does not tell.
    answers: bool | None = None
    # The addresses it answers, as ranges: every address where it refuses
    # none, empty where it refuses all, and None where HQ could not read whom
    # its configuration lets in.
    admits: tuple[str, ...] | None = None

    @property
    def forwards_to(self) -> Upstream:
        """The fixed address it forwards to: a placeholder names none."""

        return "" if decided_per_request(self.upstream) else self.upstream


# Why a route's certificate was not read where the server showed one for another name.
ANOTHERS_NAME: Final = "the server shows a certificate that does not cover this name"


def unread_again(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each route with whether its certificate went unread for the same reason in the read before."""

    before = {(each["connection_ref"], each["domain"]): each.get("certificate_unread") for each in last}
    for record in records:
        unread = record.get("certificate_unread")
        record["unread_again"] = bool(unread) and unread == before.get((record["connection_ref"], record["domain"]))
    return records


SERVER_KIND = "caddy.server"

OBSERVATIONS = (
    ObservationSpec(
        SERVER_KIND,
        "ssh",
        "Caddy",
        CaddyServerRecord,
        title=lambda record: "Running" if record.running else "Not running",
        relation="Caddy",
    ),
)
