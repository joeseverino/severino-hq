"""Caddy: the routes an edge serves, as declared. The controller reads and writes them."""

import re
from typing import Annotated, Any, Literal, get_args

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.describe import Describe

from ..certificate_authorities import authority_name
from ..connection_shapes import BlankOrConnectionRef
from ..names import normalized_hostname
from ..observations.caddy import CaddyRouteRecord, decided_per_request
from ..provider_spec import ProviderModel, ProviderSpec, ReadoutRow, SharedValue, applies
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
        return ServedCertificate(names, held.name, held.expires_on, issuer=authority_name(held.provider))
    unread = record.certificate_unread
    return ServedCertificate(names, unread=unread) if unread else None


# What may reach the Caddyfile from a declaration. The file is text, so a value
# carrying a newline or a brace would become directives of its own (a second
# site, a file server, an import), and the typed route would be arbitrary edge
# configuration. Each is one token: a hostname (a wildcard allowed), an upstream
# as host:port or scheme://host:port, a plain absolute directory. They are
# shared values (``SHARED``): the controller (controller/providers/caddy.go)
# checks the same patterns where it writes the file.
DOMAIN = (
    r"^(?:\*\.)?[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?$"
)
UPSTREAM = r"^(?:(?:https?|h2c)://)?[A-Za-z0-9](?:[A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$"
DIRECTORY = r"^(?:/[A-Za-z0-9._-]+)+/?$"


def _resolve(authored: dict[str, Any], context: Any) -> dict[str, Any]:
    connection_ref = authored.get("connection_ref", "")
    directory = ""
    for target in context.delivery_targets:
        if target.get("connection_ref") == connection_ref and target.get("kind") == "caddy":
            directory = str(target.get("certificate_directory", "") or "")
    return {
        **authored,
        "certificate_directory": directory,
        "routes": [
            {
                "domain": route.get("domain", ""),
                "upstream": route.get("upstream", ""),
            }
            for route in (context.caddy_routes() if context.caddy_routes else ())
            if route.get("connection_ref") == connection_ref and route.get("upstream")
        ],
    }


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


class CaddyRouteInFile(ProviderModel):
    """One route in the file HQ writes on a Caddy edge. The file is text, so
    each value is one token, which the controller checks again on the line
    that writes it."""

    domain: RequiredText = Field(max_length=253, pattern=DOMAIN)
    upstream: RequiredText = Field(max_length=253, pattern=UPSTREAM)


# The action that brings a server to its files in git, after changing the one
# line this route is there or changing nothing.
PUBLISH = "publish"
# What it does to the route's line first.
type CaddyPublishChange = Literal["put", "remove"]


class CaddyPublish(ProviderModel):
    """What publishing a route changes in git. The files are a server's own
    (``controller/providers/caddy_publish.go`` says where), so nothing here
    names a path or a branch."""

    repository: Annotated[RequiredText, Describe(api="The repository that keeps the files, as owner/name.")] = Field(
        max_length=140
    )
    change: Annotated[
        CaddyPublishChange | None,
        Describe(
            api="Whether the route's line is put or removed. Null changes nothing, and the server is brought to what the default branch holds."
        ),
    ] = None
    snippet: Annotated[str, Describe(api="The snippet of the server's Caddyfile a line put there imports.")] = Field(
        default="app", pattern=r"^[a-z_]+$", max_length=40
    )
    note: Annotated[
        str, Describe(api="The comment kept above a line put there; blank for none. It holds no brace.")
    ] = Field(default="", pattern=r"^[\x20-\x7a]*$", max_length=200)
    approved: Annotated[str, Describe(api="The commit whose Caddyfile an operator approved; blank where none was.")] = (
        Field(default="", max_length=40)
    )


class ResolvedCaddyRouteSpec(CaddyRouteSpec):
    publish: CaddyPublish | None = None
    certificate_directory: str = Field(default="", max_length=500, pattern=rf"^(?:|{DIRECTORY[1:-1]})$")
    routes: list[CaddyRouteInFile] = Field(default_factory=list)


class CaddyRouteStatus(ProviderModel):
    """How many routes the file HQ wrote on the edge holds."""

    routes: int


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


# Why a publish did not end with the server at the change: HQ's update plan
# does not name the repository, the App is not installed there, the repository
# keeps no files for the server, a server there holds the name already, the
# line is not one the file may hold, the default branch moved under it twice,
# the server's Caddyfile waits for approval, or the server refused the files.
type CaddyPublishRefusal = Literal[
    "not_planned", "not_installed", "no_server", "name_taken", "not_a_site", "moved", "waits_for_approval", "server"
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
    "A hostname an edge Caddy serves, and where it sends requests.",
    CaddyRouteSpec,
    ResolvedCaddyRouteSpec,
    _resolve,
    actions={"reconcile": applies(automatic=True), PUBLISH: applies()},
    reports={"reconcile": CaddyRouteStatus, PUBLISH: CaddyPublishStatus},
    label="Caddy route",
    opens_named=True,
    connection_providers=("ssh",),
    facet="proxy",
    hostnames=lambda spec: (spec["domain"],),
    origin=_origin,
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
            f"caddy on {spec.get('connection_ref', '') or 'the edge'}",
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
    # HQ's file holds only the routes it declares, so a route no declaration
    # accounts for is in the operator's Caddyfile. Declaring it would write a
    # second site block for a name the operator's file already serves.
    adoption_gap=(
        "This route is in the edge's own Caddyfile, which HQ reads and never "
        "changes. To have HQ serve a name, add a route in HQ."
    ),
    removal_gap=("HQ cannot delete Caddy routes yet, so the edge would keep serving it."),
)
DEFINITIONS = (DEFINITION,)

SHARED = (
    SharedValue(
        "CaddyCertificateDirectory",
        Annotated[str, Field(max_length=500, pattern=DIRECTORY)],
        "The directory a Caddy edge loads delivered certificates from: one plain absolute path.",
    ),
    SharedValue(
        "CaddyRequestedHost",
        Annotated[str, Field(pattern=REQUESTED_HOST)],
        "An upstream that names the host each request names, with an optional fixed port (the captured group).",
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
