"""Findings about a connection's credential: what it lacks, what it holds
that HQ does not use, and when it lapses.

Read off the facts ``topology`` puts on each connection node from
``credential_mint.credential_fixes``. Each carries the one approved fix: an
operator command that adds what the credential lacks to it, or mints a
replacement, on the operator's machine. HQ offers it and never runs it.
"""

from typing import TYPE_CHECKING, Any
lazy from urllib.parse import urlsplit

from django.utils.text import get_text_list

from hq.domains.control_plane.provider_adapters.contracts import (
    ADDRESS_FAILURE,
    NETWORK_FAILURE,
    REFUSALS,
)
from hq.platform.application.routes import reverse
lazy from hq.domains.control_plane.provider_spec import expiry_phrase

from ..answer_clock import reached
from ..findings.model import Finding, FindingEstate, FindingRule, fact_values, opens
from ..findings.steps import ByHand, Do, Outside, Yours
from ..moments import moment, when_day
from ..tone import Tone
from ..ui import counted, ended
from ..web_addresses import web_url
from ..workflow_contracts import ActionLink
from .lifecycle import UNREPORTED_FACT
lazy from ..moments import expiry_words

if TYPE_CHECKING:
    from ..topology_model import TopologyRecord
from ..labels import say
lazy from .credential_mint import address_fields, operator_steps

# Fact keys a connection node carries; ``topology`` writes them.
FAILURE = "connection-failure"
# When its controller's report came with no connections at all.
UNREPORTED = UNREPORTED_FACT
ENDPOINT = "connection-endpoint"
MISSING = "credential-missing"
# A write it is granted that nothing HQ does uses.
SURPLUS = "credential-surplus"
UNSEEN = "credential-unseen"
EXPIRES = "credential-expires"
MINT = "credential-mint"
MINT_NOTE = "credential-mint-note"
# Each step taken before the mint command, its label then its sentence, in order.
MINT_BEFORE_LABEL = "credential-mint-before-label"
MINT_BEFORE = "credential-mint-before"
# The command that adds what it is missing to the credential it has.
ADDS = "credential-adds"
BY_HAND = "credential-by-hand"
# Each page its step by hand is taken on, its words then its address, in order.
GRANT_PAGE = "credential-grant-page"
GRANT_URL = "credential-grant-url"


def credential_facts(fix: Any) -> tuple[tuple[str, str], ...]:
    """The facts one ``CredentialFix`` puts on its connection node."""

    if fix is None or not fix.needed:
        return ()
    found = [(MISSING, name) for name in fix.missing]
    found += [(SURPLUS, name) for name in fix.surplus]
    found += [(UNSEEN, label) for label in fix.unseen]
    if fix.expiring:
        found.append((EXPIRES, fix.expires_at.isoformat()))
    found += [fact for label, text in fix.before for fact in ((MINT_BEFORE_LABEL, label), (MINT_BEFORE, text))]
    if fix.command:
        found.append((MINT, fix.command))
    if fix.adds:
        found.append((ADDS, fix.adds))
    found += [(MINT_NOTE, gap) for gap in fix.gaps]
    if fix.by_hand:
        found.append((BY_HAND, fix.by_hand))
    found += [fact for label, url in fix.pages for fact in ((GRANT_PAGE, label), (GRANT_URL, url))]
    return tuple(found)


def grant_pages(node: Any) -> tuple[ActionLink, ...]:
    """The provider's pages a connection node's credential is granted on."""

    return tuple(
        opens(label, url)
        for label, url in zip(fact_values(node, GRANT_PAGE), fact_values(node, GRANT_URL), strict=True)
        if web_url(url)
    )


def _granted_on(_finding: Finding, node: TopologyRecord | None) -> ActionLink:
    """Where a connection's missing permission is granted: its provider's
    first page for it, else the connections page, whose step names it."""

    pages = grant_pages(node) if node is not None else ()
    return pages[0] if pages else opens("Open connections", node.url if node else reverse("control_plane:connections"))


def mint_steps(node: Any) -> tuple[ByHand | Do, ...]:
    """The mint step a connection node's facts describe, for a finding."""

    return operator_steps(
        next(iter(fact_values(node, MINT)), ""),
        fact_values(node, MINT_NOTE),
        next(iter(fact_values(node, BY_HAND)), ""),
        fact_values(node, MISSING),
        next(iter(fact_values(node, ADDS)), ""),
        fact_values(node, SURPLUS),
        tuple(zip(fact_values(node, MINT_BEFORE_LABEL), fact_values(node, MINT_BEFORE), strict=True)),
    )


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
    if failure == ADDRESS_FAILURE:
        return (
            Do(
                f"Point the connection at {_service(node)}'s own API address",
                notes=(
                    *((f"{endpoint} is not the API.",) if endpoint else ()),
                    ended(f"Set the address in the connection's 1Password item, {address_fields()}"),
                ),
                label="Fix API address",
            ),
        )
    if failure == NETWORK_FAILURE:
        where = _host(endpoint) or "the machine it points at"
        return (Do(f"Check that {where} is up and the controller can reach it", label="Check service"),)
    if failure in REFUSALS:
        return mint_steps(node) or (
            Do("Replace the credential in the connection's 1Password item", label="Replace credential"),
        )
    return ()


def _service(node: Any) -> str:
    """What a connection talks to, by the name its owner knows it by."""

    return node.subtitle or "the service"


def _host(endpoint: str) -> str:
    text = str(endpoint or "").strip()
    if "://" in text:
        return urlsplit(text).hostname or ""
    return text.rsplit(":", 1)[0] if text.count(":") == 1 else text


# The finding a credential short of a permission, or holding a write HQ
# does not use, raises, which HQ's standard points at rather than raising its own.
MISSING_PERMISSIONS, MISSING_PERMISSIONS_TITLE = "credential-missing-permissions", "Token permissions to change"


def missing_permissions(estate: FindingEstate) -> tuple[Finding, ...]:
    """A valid credential the provider refuses some readings, or that holds
    a write nothing HQ does uses, named by permission."""

    found = []
    for node in estate.nodes():
        missing, surplus = fact_values(node, MISSING), fact_values(node, SURPLUS)
        if node.kind != "connection" or not (missing or surplus):
            continue
        unseen = fact_values(node, UNSEEN)
        unused = ended(f"Unused: {get_text_list(list(surplus), 'and')}") if surplus else ""
        found.append(
            Finding(
                rule=MISSING_PERMISSIONS,
                subject=node.id,
                claim=f"Its token is missing {counted(len(missing), 'permission')}"
                if missing
                else f"Its token holds {counted(len(surplus), 'write')} HQ does not use",
                severity=Tone.ATTENTION,
                gist=ended(f"Missing {get_text_list(list(missing), 'and')}") if missing else unused,
                evidence=(
                    *(("Missing", name) for name in missing),
                    *(("Cannot read", label) for label in unseen),
                    *(("Not used", name) for name in surplus),
                ),
                fixes=mint_steps(node),
                offers=grant_pages(node)[1:],
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


def expiring(estate: FindingEstate) -> tuple[Finding, ...]:
    """A credential inside its renewal window, or past it."""

    found = []
    for node in estate.nodes():
        if node.kind != "connection":
            continue
        stamp = next(iter(fact_values(node, EXPIRES)), "")
        when = moment(stamp)
        if when is None:
            continue
        expired = reached(when)
        found.append(
            Finding(
                rule="credential-expiring",
                subject=node.id,
                claim=say(t"Its token {expiry_words(when)}"),
                severity=Tone.SERIOUS if expired else Tone.ATTENTION,
                gist=ended(f"{'Expired' if expired else 'Expires'} {when_day(when)}"),
                evidence=(("Expiry", expiry_phrase(stamp)),),
                fixes=mint_steps(node),
            )
        )
    return tuple(sorted(found, key=lambda finding: finding.said))


_CANNOT_ISSUE = "HQ cannot issue a token."

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        MISSING_PERMISSIONS,
        MISSING_PERMISSIONS_TITLE,
        Tone.ATTENTION,
        missing_permissions,
        remedy=Outside(
            Do(
                "Grant the missing permissions, or take back what HQ does not use, by the step on the connection's page.",
                label="Fix permissions",
            ),
            "Only its provider grants a token a permission.",
            _granted_on,
        ),
        bars={Tone.ATTENTION: "a token lacks a permission HQ uses, or holds a write it does not"},
    ),
    FindingRule(
        "credential-expiring",
        "Token expiring",
        Tone.ATTENTION,
        expiring,
        remedy=Yours(Do("Make a new token from the connection's page.", label="Make token"), _CANNOT_ISSUE),
        bars={
            Tone.SERIOUS: "a token has expired",
            Tone.ATTENTION: "a token is inside its renewal window",
        },
    ),
)
