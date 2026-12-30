"""Findings about a connection's credential: what it lacks, what it holds
that HQ does not use, and when it lapses.

Read off ``credential_mint.credential_fixes``. Each carries the one approved
fix: an operator command that adds what the credential lacks to it, or mints a
replacement, on the operator's machine. HQ offers it and never runs it.
"""

from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.provider_adapters.contracts import (
    ADDRESS_FAILURE,
    NETWORK_FAILURE,
    REFUSALS,
)
from hq.platform.application.routes import reverse
from hq.platform.core.network import host_of

from ..answer_clock import reached
from ..findings.model import Finding, FindingEstate, FindingRule, Level, fact_values, opens
from ..findings.steps import ByHand, Do, Outside, Yours
from ..tone import Tone
from ..ui import counted, ended
from ..web_addresses import web_url
from ..workflow_contracts import ActionLink
from .lifecycle import UNREPORTED_FACT
lazy from ..moments import expiry_words, when_day

if TYPE_CHECKING:
    from ..topology_model import TopologyRecord
lazy from hq.domains.control_plane.connection_kinds import connection_kinds

from ..labels import say
lazy from .credential_mint import ADDRESS_VARIABLE, CredentialFix, address_fields, credential_fixes

# Fact keys a connection node carries; ``topology`` writes them.
FAILURE = "connection-failure"
# When its controller's report came with no connections at all.
UNREPORTED = UNREPORTED_FACT
ENDPOINT = "connection-endpoint"


def fix_of(node: Any) -> CredentialFix | None:
    """The fix a connection node's credential needs, or None."""

    fix = credential_fixes().get(node.connection_ref) if node.kind == "connection" else None
    return fix if fix and fix.needed else None


def mint_steps(node: Any) -> tuple[ByHand | Do, ...]:
    """The steps that put a connection node's credential right."""

    return fix.steps if (fix := fix_of(node)) else ()


def _granted_on(finding: Finding, node: TopologyRecord | None) -> ActionLink:
    """Where a connection's missing permission is granted: its provider's
    first page for it, else the connections page, whose step names it."""

    return finding.primary or opens("Open connections", node.url if node else reverse("control_plane:connections"))


# Why a connection's probe failed, as a finding's evidence says it.
FAILURE_LABELS = {
    "credential": "Credential refused",
    "permission": "Permission refused",
    ADDRESS_FAILURE: "The address is not the API",
    NETWORK_FAILURE: "No answer",
}


def failure_of_node(node: Any) -> str:
    """Why the connection's last probe failed, one of ``FAILURES``, or ""."""

    return next(iter(fact_values(node, FAILURE)), "")


def answer_steps(node: Any) -> tuple[ByHand | Do, ...]:
    """The fix for a connection that does not answer, following why it did not."""

    failure = failure_of_node(node)
    endpoint = next(iter(fact_values(node, ENDPOINT)), "")
    fix = credential_fixes().get(node.connection_ref)
    if failure == ADDRESS_FAILURE and fix and fix.kept:
        # A provider with one address of its own takes none to put right.
        stated = any(setting.name == ADDRESS_VARIABLE for setting in connection_kinds()[fix.provider].stated)
        return (fix.connect({ADDRESS_VARIABLE.lower(): ADDRESS_VARIABLE}),) if stated else ()
    if failure == ADDRESS_FAILURE:
        return (
            Do(
                f"Point the connection at {service_of(node)}'s own API address",
                notes=(
                    *((f"{endpoint} is not the API.",) if endpoint else ()),
                    ended(f"Set the address in the connection's 1Password item, {address_fields()}"),
                ),
                label="Fix API address",
            ),
        )
    if failure == NETWORK_FAILURE:
        where = host_of(endpoint) or "the machine it points at"
        return (Do(f"Check that {where} is up and the controller can reach it", label="Check service"),)
    if failure in REFUSALS:
        return mint_steps(node) or (
            fix.reconnect
            if fix and fix.kept
            else Do("Replace the credential in the connection's 1Password item", label="Replace credential"),
        )
    return ()


def service_of(node: Any) -> str:
    """What a connection talks to, by the name its owner knows it by."""

    return node.subtitle or "the service"


# The finding a credential short of a permission, or holding a write HQ
# does not use, raises, which HQ's security checks point at rather than raising its own.
MISSING_PERMISSIONS, MISSING_PERMISSIONS_TITLE = "credential-missing-permissions", "Token permissions to change"


def missing_permissions(estate: FindingEstate) -> tuple[Finding, ...]:
    """A valid credential the provider refuses some readings, or that holds
    a write nothing HQ does uses, named by permission."""

    found = []
    for node in estate.nodes():
        fix = fix_of(node)
        if fix is None or not (fix.missing or fix.surplus):
            continue
        missing, surplus = fix.missing, fix.surplus
        unused = ended(f"Unused: {get_text_list(list(surplus), 'and')}") if surplus else ""
        pages = tuple(opens(label, url) for label, url in fix.pages if web_url(url))
        found.append(
            Finding(
                subject=node.id,
                claim=f"Missing {counted(len(missing), 'permission')}"
                if missing
                else counted(len(surplus), "unused write permission", "unused write permissions"),
                gist=ended(f"Missing {get_text_list(list(missing), 'and')}") if missing else unused,
                evidence=(
                    *(("Missing", name) for name in missing),
                    *(("Cannot read", label) for label in fix.unseen),
                    *(("Not used", name) for name in surplus),
                ),
                steps=fix.steps,
                primary=next(iter(pages), None),
                offers=pages[1:],
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


_EXPIRES_SOON = Level(Tone.ATTENTION, "a token is inside its renewal window")
_EXPIRED = Level(Tone.SERIOUS, "a token has expired, so its service refuses it")


def expiring(estate: FindingEstate) -> tuple[Finding, ...]:
    """A credential inside its renewal window, or past it."""

    found = []
    for node in estate.nodes():
        fix = fix_of(node)
        if fix is None or not fix.expiring or (when := fix.expires_at) is None:
            continue
        expired = reached(when)
        found.append(
            Finding(
                subject=node.id,
                claim=say(t"Its token {expiry_words(when)}"),
                crossed=_EXPIRED if expired else _EXPIRES_SOON,
                gist=ended(f"{'Expired' if expired else 'Expires'} {when_day(when)}"),
                evidence=(("Expiry", fix.expiry),),
                steps=fix.steps,
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        MISSING_PERMISSIONS,
        MISSING_PERMISSIONS_TITLE,
        (Level(Tone.ATTENTION, "a token lacks a permission HQ uses, or can write where HQ never does"),),
        missing_permissions,
        gathered=True,
        remedy=Outside(
            Do(
                "Add the missing permissions or remove the unused ones.",
                label="Fix permissions",
            ),
            _granted_on,
        ),
    ),
    FindingRule(
        "credential-expiring",
        "Token expiring",
        (_EXPIRES_SOON, _EXPIRED),
        expiring,
        gathered=True,
        remedy=Yours(Do("Make a new token from the connection's page.", label="Make token")),
    ),
)
