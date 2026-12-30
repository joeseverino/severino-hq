"""Caddy: the routes a server serves, as its config says them, and what puts one there or takes it out."""

import re
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.application.ui import counted

from ..connection_shapes import BlankOrConnectionRef
from ..names import HOSTNAME_PATTERN, SITE_NAME_PATTERN, normalized_hostname
from ..observations import caddy as readings
from ..observations.caddy import (
    ANOTHERS_NAME,
    CaddyFault,
    CaddyFiles,
    CaddyRouteRecord,
    CaddySite,
    decided_per_request,
    unread_again,
)
from ..provider_spec import ProviderModel, ProviderSpec, ReadoutRow, SharedValue, applies, locked
from .contracts import GitMerge, Landed, ServedCertificate

CADDY_ROUTE_KIND = "caddy.route"
OBSERVATIONS = readings.OBSERVATIONS


# The placeholders that stand for the host the request itself names; its group
# is the fixed port, when one follows.
REQUESTED_HOST = r"^\{http\.request\.host(?:port)?\}(?::([0-9]{1,5}))?$"
_REQUESTED_HOST = re.compile(REQUESTED_HOST)


def _hands_off_to(upstream: str) -> str:
    """Where a route sends requests, as a sentence fragment for its readout."""

    if not upstream:
        return "no one address"
    matched = _REQUESTED_HOST.fullmatch(upstream)
    if matched:
        port = matched.group(1)
        return "the host each request names" + (f", on port {port}" if port else "")
    if decided_per_request(upstream):
        return f"decided per request ({upstream})"
    return upstream


def _handles(record: CaddyRouteRecord) -> str:
    """What a route with no one address does with a request."""

    if record.several:
        return f"Splits between {counted(len(record.several), 'app')}"
    return "Forwards to the host asked for" if record.upstream else "Answers itself"


def served_certificate(record: CaddyRouteRecord) -> ServedCertificate | None:
    """The certificate a route record serves its name with, or why it cannot say."""

    names, held = (record.domain,), record.certificate
    if held is not None and held.name:
        life = held.expires_on - held.not_before if held.expires_on and held.not_before else None
        return ServedCertificate(names, held.name, held.expires_on, issuer=held.provider, life=life, renewed_by="Caddy")
    if not (unread := record.certificate_unread):
        return None
    return ServedCertificate(names, unread=unread, anothers=unread == ANOTHERS_NAME, again=record.unread_again)


# Each is one token: a hostname (a wildcard allowed), and an upstream as
# host:port or scheme://host:port.
DOMAIN = rf"^(?:\*\.)?{HOSTNAME_PATTERN[1:]}"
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
    upstream: Annotated[str, Describe(api="Where Caddy sends the request, usually a container and port.")] = Field(
        default="",
        max_length=253,
        pattern=rf"^(?:|{UPSTREAM[1:-1]})$",
        title="Forwards to",
    )


# The action that brings a server to its files in git, after changing one site
# there or changing nothing.
PUBLISH = "publish"


# A machine's folder in the repository, and what a site's line there holds
# (``SHARED``).
SERVER = r"^[a-z0-9-]+$"
SNIPPET = r"^[a-z_]+$"
NOTE = r"^[\x20-\x7a]*$"
SITE_UPSTREAM = r"^[1-9][0-9]{1,4}$"


@MESSAGE
class PublishAsked(TypedDict):
    """What a publish of a route changes in git, as it was asked for.
    The files are a server's own (``controller/providers/caddy_publish.go``
    says where), so nothing here names a path or a branch."""

    repository: str
    """The repository that keeps the files, as owner/name."""
    server: Annotated[str, Field(pattern=SERVER, max_length=100)]
    """The machine whose folder holds them, by its name in HQ."""
    was: CaddySite | None
    """The site as whoever asked saw it in git, under the name it had; null where it held none of that name. Git
    holding another refuses it.
    """
    now: CaddySite | None
    """The site as git is to hold it, ``was`` in its place under another name too; null takes it out. With ``was`` null too nothing changes there, and the server
    is brought to what the default branch holds.
    """
    approved: str
    """What an operator approved, by the name ``waits_for`` gave it; blank where nothing was."""
    compares: NotRequired[bool]
    """Whether a server only brought to its folder says what it would load, and loads nothing, while the setup its
    commit brings is still to be applied.
    """


@MESSAGE
class PublishInput(PublishAsked, Landed):
    """What a claimed publish of a route changes in git, as it was asked for. The files are a server's own, so nothing
    here names a path or a branch."""


def publish_title(server: str, site: str, *, was: object, now: object, renames: str = "") -> str:
    """What a publish is called wherever it is named: by ``site`` as it was
    and is to be, by the name it ``renames`` too, or by its server where that
    is only brought to what git holds."""

    if renames:
        return f"Rename {renames} to {site}"
    if not was and not now:
        return f"Update {server} from git"
    return f"{'Remove' if not now else 'Change' if was else 'Publish'} {site}"


class CaddyApplied(ProviderModel):
    """That the server's Caddy loaded what git holds, and kept it."""

    at: str


class CaddySiteAnswer(ProviderModel):
    """Whether a site's own service answered through Caddy, or its name shows
    a certificate the server does not trust, and the address its name led to
    where the controller runs, "" for none."""

    name: str
    answers: bool
    untrusted: bool = False
    address: str = ""


class CaddyAnswered(ProviderModel):
    """Every site of the server, as each answered."""

    at: str
    sites: list[CaddySiteAnswer]


class CaddyFilesChange(ProviderModel):
    """The text of a server's files as it holds them, null where no commit
    ever held those, and as git does."""

    was: CaddyFiles | None
    now: CaddyFiles


class CaddyPublishStatus(ProviderModel):
    """Each step a publish reached and when it ended. One it did not reach is
    absent, and one asked again names what an earlier try did."""

    merged: GitMerge | None = None
    applied: CaddyApplied | None = None
    answered: CaddyAnswered | None = None
    # The merge that undid the change in git.
    put_back: GitMerge | None = None
    # Why the server refused what git holds.
    refused: CaddyFault | None = None
    # What the server waits to have approved: the Caddyfile's git blob, or the name of that, the shared file and the sites it loses.
    waits_for: str = ""
    # What that approval is given to.
    changes: CaddyFilesChange | None = None
    # The git blob of each file the server was asked to load.
    judged: CaddyFiles | None = None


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
    label="Proxy host",
    # Declared only as what a publish acts on, and gone once that ends.
    declaration_only=True,
    ends_with=PUBLISH,
    lands="hq.platform.application.site_publish:landing",
    opens_named=True,
    connection_providers=("ssh",),
    facet="proxy",
    home="hq.platform.application.services:service_page",
    hostnames=lambda spec: (spec["domain"],),
    origin=_origin,
    admits=lambda record: record.admits,
    sign_ins=lambda record: record.sign_ins,
    several=lambda record: record.several,
    site_answered=lambda record: record.answers,
    handles=_handles,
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
            "Forwards to",
            "",
            _hands_off_to(str(spec.get("upstream", "") or "").strip()),
            ("upstream", "to_requested_host"),
        ),
    ),
    record=CaddyRouteRecord,
    from_last=unread_again,
    adoption_gap="Change this route in the server's own Caddy files.",
)
DEFINITIONS = (DEFINITION,)

SHARED = (
    SharedValue(
        "CaddyCertificateUnread",
        (ANOTHERS_NAME,),
        "What a caddy.route record says of its certificate where the server showed one for another name.",
        varnames=("CaddyAnothersName",),
    ),
    SharedValue(
        "CaddySiteName",
        Annotated[str, Field(pattern=SITE_NAME_PATTERN)],
        "The hostname a site answers at, as a command or a server's file names it.",
    ),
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
)
