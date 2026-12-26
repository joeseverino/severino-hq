"""Caddy: the routes a server serves, as its config says them, and what puts one there or takes it out."""

import re
from typing import Annotated, Any, Literal, TypedDict, get_args

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import MESSAGE

from ..connection_shapes import BlankOrConnectionRef
from ..names import normalized_hostname
from ..observations.caddy import CaddyRouteRecord, decided_per_request
from ..provider_spec import ProviderModel, ProviderSpec, ReadoutRow, SharedValue, applies, locked
from .contracts import ServedCertificate

CADDY_ROUTE_KIND = "caddy.route"


# The placeholders that stand for the host the request itself names; its group
# is the fixed port, when one follows.
REQUESTED_HOST = r"^\{http\.request\.host(?:port)?\}(?::([0-9]{1,5}))?$"
_REQUESTED_HOST = re.compile(REQUESTED_HOST)


def _hands_off_to(upstream: str) -> str:
    """Where a route sends requests, as a sentence fragment for its readout."""

    if not upstream:
        return "Caddy answers this itself"
    matched = _REQUESTED_HOST.fullmatch(upstream)
    if matched:
        port = matched.group(1)
        return "the host each request names" + (f", on port {port}" if port else "")
    if decided_per_request(upstream):
        return f"decided per request ({upstream})"
    return upstream


def served_certificate(record: CaddyRouteRecord) -> ServedCertificate | None:
    """The certificate a route record serves its name with, or why it cannot say."""

    names, held = (record.domain,), record.certificate
    if held is not None and held.name:
        return ServedCertificate(names, held.name, held.expires_on, issuer=held.provider)
    unread = record.certificate_unread
    return ServedCertificate(names, unread=unread) if unread else None


# Each is one token: a hostname (a wildcard allowed), and an upstream as
# host:port or scheme://host:port.
DOMAIN = (
    r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$"
)
UPSTREAM = r"^(?:(?:https?|h2c)://)?[A-Za-z0-9](?:[A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$"


class CaddyRouteSpec(ProviderModel):
    """One name Caddy serves, and where it hands each request off to."""

    connection_ref: Annotated[
        BlankOrConnectionRef, Describe(api="The connection to the host that serves this route.")
    ] = Field(
        default="",
        title="Caddy",
    )
    domain: Annotated[RequiredText, Describe(api="The hostname this route serves.")] = Field(
        max_length=253,
        pattern=DOMAIN,
        title="Hostname",
    )
    upstream: str = Field(
        default="",
        max_length=253,
        pattern=rf"^(?:|{UPSTREAM[1:-1]})$",
        title="Hands off to",
        description=("Where Caddy sends the request, usually a container and port."),
    )


# The action that brings a server to its files in git, after changing the one
# line this route is there or changing nothing.
PUBLISH = "publish"
# What it does to the route's line first.
type CaddyPublishChange = Literal["put", "remove"]


# A machine's folder in the repository, and what a site's line there holds
# (``SHARED``).
SERVER = r"^[a-z0-9-]+$"
SNIPPET = r"^[a-z_]+$"
NOTE = r"^[\x20-\x7a]*$"
SITE_UPSTREAM = r"^[1-9][0-9]{1,4}$"


@MESSAGE
class PublishInput(TypedDict):
    """What a claimed publish of a route changes in git, as it was asked for.
    The files are a server's own (``controller/providers/caddy_publish.go``
    says where), so nothing here names a path or a branch."""

    repository: str
    """The repository that keeps the files, as owner/name."""
    server: Annotated[str, Field(pattern=SERVER, max_length=100)]
    """The machine whose folder holds them, by its name in HQ."""
    change: CaddyPublishChange | None
    """Whether the route's line is put or removed. Null changes nothing, and the server is brought to what the
    default branch holds.
    """
    snippet: str
    """The snippet of the server's Caddyfile a line put there imports."""
    note: str
    """The comment kept above a line put there; blank for none."""
    approved: str
    """The commit whose Caddyfile an operator approved; blank where none was."""
    served: str
    """The commit the server last served, which a Caddyfile that waits is compared with; blank for none."""


class CaddyMerge(ProviderModel):
    """A pull request the controller merged, and the commit its merge made."""

    at: str
    number: int
    url: str
    commit: str


class CaddyWritten(ProviderModel):
    """The commit on the change's own branch."""

    at: str
    commit: str


class CaddyServed(ProviderModel):
    """The commit whose files the server's Caddy loaded."""

    at: str
    commit: str


class CaddySiteAnswer(ProviderModel):
    """Whether a site's own service answered through Caddy."""

    name: str
    answers: bool


class CaddyAnswered(ProviderModel):
    """Every site of the server, as each answered."""

    at: str
    sites: list[CaddySiteAnswer]


class CaddyPutBack(CaddyMerge):
    """The merge that undid the change in git, and why the server refused it."""

    reason: str


class CaddyfileChange(ProviderModel):
    """A server's Caddyfile as it last served it, blank for never, and as the commit that waits holds it."""

    was: str
    now: str


# Why a publish did not end with the server at the change: HQ's update plan
# does not name the repository, the App is not installed there, the repository
# keeps no files for the server, a server there holds the name already, the
# line is not one the file may hold, the default branch moved under it twice,
# GitHub would not merge it, the server's Caddyfile waits for approval, or the
# server refused the files.
type CaddyPublishRefusal = Literal[
    "not_planned",
    "not_installed",
    "no_server",
    "name_taken",
    "not_a_site",
    "moved",
    "not_merged",
    "waits_for_approval",
    "server",
]


class CaddyPublishStatus(ProviderModel):
    """Each step a publish reached and when it ended. One it did not reach is
    absent, and one asked again names what an earlier try did."""

    written: CaddyWritten | None = None
    merged: CaddyMerge | None = None
    served: CaddyServed | None = None
    answered: CaddyAnswered | None = None
    put_back: CaddyPutBack | None = None
    refused: CaddyPublishRefusal | None = None
    # The commit whose Caddyfile waits for approval, where that is why.
    waits_for: str = ""
    caddyfile: CaddyfileChange | None = None
    # The git tree of the server's folder it ruled on, or that put it back.
    folder: str = ""


def _origin(spec: dict[str, Any]) -> str:
    """The fixed address a route forwards to, or "" when it has none.

    A route Caddy answers itself has none, and neither has one whose upstream
    is decided per request: a placeholder is not a hostname or a port.
    """

    upstream = str(spec.get("upstream", "") or "").strip()
    return "" if decided_per_request(upstream) else upstream


def _identity(spec: dict[str, Any]) -> tuple[str, ...]:
    return (
        str(spec.get("connection_ref", "") or ""),
        normalized_hostname(str(spec.get("domain", "") or "")),
    )


DEFINITION = ProviderSpec(
    CADDY_ROUTE_KIND,
    "A hostname a server's Caddy serves, and where it sends requests.",
    CaddyRouteSpec,
    actions={"reconcile": locked("Nothing to apply. Publish it from Services."), PUBLISH: applies()},
    reports={PUBLISH: CaddyPublishStatus},
    label="Caddy route",
    # Declared only as what a publish acts on, and gone once that ends.
    declaration_only=True,
    ends_with=PUBLISH,
    opens_named=True,
    connection_providers=("ssh",),
    facet="proxy",
    hostnames=lambda spec: (spec["domain"],),
    origin=_origin,
    admits=lambda record: record.admits,
    served_certificate=served_certificate,
    identity=_identity,
    _from_record=lambda record: {
        "connection_ref": record.connection_ref,
        "domain": record.domain,
        "upstream": record.upstream,
    },
    key_hint=lambda spec: f"{normalized_hostname(str(spec.get('domain', '') or ''))}-caddy",
    readout=lambda spec, _status: (
        ReadoutRow(
            "Served by",
            "",
            f"caddy on {spec.get('connection_ref', '') or 'the server'}",
            ("connection_ref",),
        ),
        ReadoutRow(
            "Hands off to",
            "",
            _hands_off_to(str(spec.get("upstream", "") or "").strip()),
            ("upstream", "to_requested_host"),
        ),
    ),
    record=CaddyRouteRecord,
    adoption_gap=(
        "This route is in the server's own Caddy files, which HQ reads. "
        "A server that takes its sites from a repository has one published there."
    ),
)
DEFINITIONS = (DEFINITION,)

SHARED = (
    SharedValue(
        "CaddyRequestedHost",
        Annotated[str, Field(pattern=REQUESTED_HOST)],
        "An upstream that names the host each request names, with an optional fixed port (the captured group).",
    ),
    SharedValue(
        "CaddySnippet",
        Annotated[str, Field(pattern=SNIPPET)],
        "A snippet of a server's Caddyfile, as a site's line imports it.",
    ),
    SharedValue(
        "CaddySiteUpstream",
        Annotated[str, Field(pattern=SITE_UPSTREAM)],
        "Where a site's line forwards: a port of the server itself.",
    ),
    SharedValue(
        "CaddySiteNote",
        Annotated[str, Field(pattern=NOTE)],
        "The comment kept above a site's line: printable, and with no brace, since Caddy replaces {$VAR} before it "
        "knows a comment.",
    ),
    SharedValue(
        "CaddyPublishChange", get_args(CaddyPublishChange.__value__), "What a publish does to a route's line in git."
    ),
    SharedValue(
        "CaddyPublishRefusal",
        get_args(CaddyPublishRefusal.__value__),
        "Why a publish did not end with the server at the change, as its status says it.",
    ),
)
