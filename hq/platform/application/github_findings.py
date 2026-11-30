"""Findings about the GitHub App itself: who else spends its hourly
allowance, whether its webhook reaches HQ, and whether its installations
cover every repository HQ acts on and grant what the App is registered with.

GitHub records nothing readable when a leaked App key is used for reads, so
what others spent of the hour is the one sign there is (docs/Security.md).
HQ is never dialed, so GitHub's delivery log is the one place a delivery the
events Worker refused, or never received, shows.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.contract import stored_record
from hq.domains.control_plane.observations.github import (
    ALLOWANCE_KIND,
    INSTALLATION_KIND,
    OTHERS_SPENT_ATTENTION,
    PROVIDER,
    WEBHOOK_KIND,
    Delivery,
    WebhookRecord,
    app_settings,
)
from hq.domains.control_plane.provider_adapters import INBOUND, github as delivery

from . import dependency_updates
from .absence import NoneHeld
from .action_links import ActionLink
from .entity_links import web_url
from .facts import records_for_connection
from .findings.model import Finding, FindingEstate, FindingRule, opens
from .findings.steps import ByHand, Do, Why
from .github_public import repository_key
from .moments import moment, when, when_at
from .plugins import installed_plugins
from .tone import Tone
from .ui import counted, ended

RULE = "github-others-spent"
WEBHOOK_RULE = "github-webhook"

# GitHub's own command for a private key's fingerprint, from "Managing private
# keys for GitHub Apps": what the App's settings list beside each key.
FINGERPRINT_COMMAND = "openssl rsa -in PATH_TO_PEM_FILE -pubout -outform DER | openssl sha256 -binary | openssl base64"

STEPS = (
    Do(
        "Open the App's settings on GitHub and count the keys under Private keys. Each one listed can sign for the App."
    ),
    ByHand(
        "Take the fingerprint of the key HQ holds, and compare it with the ones GitHub lists.",
        FINGERPRINT_COMMAND,
        Why.OTHER_MACHINE,
        notes=(
            "The GitHub App connection in HQ shows the same fingerprint beside the App's name.",
            "GitHub lists no key through its API, so only its settings page can say how many there are.",
        ),
    ),
    Do(
        "Delete every key that is not HQ's. Then rotate HQ's: generate a new key, store it with "
        "mise run wire-github-app, and delete the old one.",
        notes=("A token issued under the old key lasts up to an hour after the key is deleted.",),
    ),
)


def _between(since: str, until: str) -> str:
    start, end = moment(since), moment(until)
    if start is None or end is None:
        return "this hour"
    return f"between {when_at(start)} and {when_at(end)}"


@dataclass(frozen=True, slots=True)
class OthersSpent:
    """What everything besides HQ's sweeps spent of one installation's hour."""

    account: str
    requests: int
    since: str
    until: str


def _others_spent(record: Mapping[str, Any]) -> OthersSpent | None:
    """What an allowance record says others spent, once it passes ``OTHERS_SPENT_ATTENTION``."""

    spent = record.get("others_spent")
    if spent is None or int(spent) < OTHERS_SPENT_ATTENTION:
        return None
    return OthersSpent(
        str(record.get("account", "")), int(spent), str(record.get("others_since", "")), str(record["started_at"])
    )


def others_spent(estate: FindingEstate) -> tuple[Finding, ...]:
    """A GitHub App connection whose installation something besides HQ's
    sweeps spent more of in one hour than the deploy pipeline and the
    dependency update run take."""

    found = []
    for node in estate.nodes():
        if node.kind != "connection" or node.provider != PROVIDER:
            continue
        said = (_others_spent(record) for record in records_for_connection(ALLOWANCE_KIND, node.connection_ref))
        for spend in dict.fromkeys(item for item in said if item is not None):
            account = spend.account
            between = _between(spend.since, spend.until)
            spent = f"{spend.requests:,}"
            on = f" on {account}" if account else ""
            found.append(
                Finding(
                    rule=RULE,
                    subject=node.id,
                    part=account,
                    claim=f"Something besides HQ spent {spent} GitHub requests{on}",
                    severity=Tone.ATTENTION,
                    explanation="Check whether its key or a token leaked.",
                    evidence=(
                        ("Requests", spent),
                        ("When", between),
                        *((("Account", account),) if account else ()),
                        ("Usual at most", f"{OTHERS_SPENT_ATTENTION:,} an hour"),
                    ),
                    fixes=STEPS,
                )
            )
    return tuple(sorted(found, key=lambda finding: finding.said))


# Each event HQ takes from the App, by the name the App's settings tick it under.
TAKEN = tuple(dict.fromkeys(event.partition(".")[0] for event in INBOUND[PROVIDER].events))


def _unsubscribed(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The events HQ takes that the App is not subscribed to, once its
    webhook is in use: one that has delivered, or subscribes to any of them.
    An App never pointed at HQ is not set up, which is nothing to raise."""

    subscribed = set(record.get("events") or ())
    if not record.get("deliveries") and not subscribed & set(TAKEN):
        return ()
    return tuple(event for event in TAKEN if event not in subscribed)


def _webhook(record: Mapping[str, Any], subject: str, now) -> Finding | None:
    failing = int(record.get("failing") or 0)
    missing = _unsubscribed(record)
    if not failing and not missing:
        return None
    settings = web_url(app_settings(record))
    events = get_text_list(list(missing), "and")
    facts: list[tuple[str, str]] = []
    if failing:
        newest = stored_record(WEBHOOK_KIND, record, WebhookRecord).newest or Delivery(event="")
        claim = f"{counted(failing, 'webhook delivery', 'webhook deliveries')} to HQ failed"
        facts += [
            ("Answer", f"{newest.status_code or ''} {newest.status}".strip() or NoneHeld("answer").words),
            ("Event", newest.event),
            ("Delivered", when(newest.delivered_at, now=now)),
        ]
    else:
        claim = f"The GitHub App does not send {events}"
    if missing:
        facts.append(("Not subscribed", events))
    return Finding(
        rule=WEBHOOK_RULE,
        subject=subject,
        part=str(record.get("app", "")),
        claim=claim,
        severity=Tone.ATTENTION,
        explanation="Changes on GitHub show only once HQ next reads them.",
        evidence=tuple(facts),
        primary=opens("Open the App's settings", settings) if settings else None,
        fixes=(
            *((Do(f"Tick {events} under Subscribe to events, then save."),) if missing else ()),
            *((Do("Read the failed delivery's answer under Advanced, in Recent Deliveries."),) if failing else ()),
        ),
    )


def webhook(estate: FindingEstate) -> tuple[Finding, ...]:
    """A GitHub App whose newest webhook deliveries failed, or that is not
    subscribed to an event HQ takes from it (``INBOUND``)."""

    found = (
        _webhook(record, node.id, estate.now)
        for node in estate.nodes()
        if node.kind == "connection" and node.provider == PROVIDER
        for record in records_for_connection(WEBHOOK_KIND, node.connection_ref)
    )
    return tuple(finding for finding in found if finding is not None)


UNREACHED_RULE = "github-unreached"
UNGRANTED_RULE = "github-ungranted"
# What HQ's App is registered with: the one declaration of its permissions.
APPS = Path(settings.BASE_DIR) / "deploy" / "github-apps.json"
# GitHub's access levels, least first.
LEVELS = ("read", "write", "admin")


@cache
def registered() -> Mapping[str, str]:
    """Each permission deploy/github-apps.json registers HQ's App with, and its level."""

    return json.loads(APPS.read_text(encoding="utf-8"))["apps"]["hq"]["permissions"]


def configured() -> dict[str, tuple[str, str]]:
    """Each repository HQ acts on, by ``repository_key``: its name and what
    names it. Each is read from where it is declared: the composition set,
    the deploy declaration, and the projects opted in to dependency and app
    updates, which Renovate's run covers."""

    found: dict[str, tuple[str, str]] = {}

    def named(repository: str, by: str) -> None:
        if key := repository_key(repository):
            found.setdefault(key, (repository.strip(), by))

    for manifest in installed_plugins():
        named(manifest.source_repository, f"Extension {manifest.name}")
    for spec in ManagedResource.objects.filter(kind=delivery.KIND, enabled=True).values_list("spec", flat=True):
        named(str((spec or {}).get("repository", "")), delivery.DEFINITION.label)
    for names in dependency_updates.owners().values():
        for repository in names:
            named(repository, "Dependency updates")
    return found


def _install(owner: str, records: list[Mapping[str, Any]]) -> tuple[ActionLink | None, str]:
    """Where to let the App reach a repository of ``owner``, and the step:
    the installation's settings where it has one, else installing it there."""

    for record in records:
        if repository_key(str(record.get("account", ""))) == owner and (url := web_url(str(record.get("url", "")))):
            return opens("Open the installation's settings", url), "under Repository access, then save"
    app = next((str(record["app"]) for record in records if record.get("app")), "")
    url = web_url(f"https://github.com/apps/{app}/installations/new") if app else ""
    return (opens("Install the App", url) if url else None), f"when installing the App on {owner}"


def unreached(estate: FindingEstate) -> tuple[Finding, ...]:
    """A repository HQ acts on that no installation of its App covers, so
    every read and token for it is refused."""

    found = []
    for node in estate.nodes():
        if node.kind != "connection" or node.provider != PROVIDER:
            continue
        records = list(records_for_connection(INSTALLATION_KIND, node.connection_ref))
        if not records:
            continue
        reached = {repository_key(str(name)) for record in records for name in record.get("repositories") or ()}
        for key, (name, by) in sorted(configured().items()):
            if key in reached:
                continue
            primary, where = _install(key.partition("/")[0], records)
            found.append(
                Finding(
                    rule=UNREACHED_RULE,
                    subject=node.id,
                    part=key,
                    claim=f"Cannot reach {name}",
                    severity=Tone.ATTENTION,
                    explanation="GitHub refuses each read and token for it.",
                    evidence=(("Repository", name), ("Named by", by)),
                    primary=primary,
                    fixes=(Do(ended(f"Choose {name} {where}")),),
                )
            )
    return tuple(found)


def _short(level: str, wanted: str) -> bool:
    """Whether ``level`` grants less than ``wanted``."""

    rank = {name: index for index, name in enumerate(LEVELS)}
    return rank.get(level, -1) < rank.get(wanted, len(LEVELS))


def ungranted(estate: FindingEstate) -> tuple[Finding, ...]:
    """An installation granting less than HQ's App is registered with
    (deploy/github-apps.json): GitHub refuses a token asking for the rest."""

    found = []
    for node in estate.nodes():
        if node.kind != "connection" or node.provider != PROVIDER:
            continue
        for record in records_for_connection(INSTALLATION_KIND, node.connection_ref):
            granted = record.get("permissions") or {}
            missing = [
                f"{name} {wanted}"
                for name, wanted in sorted(registered().items())
                if _short(granted.get(name, ""), wanted)
            ]
            if not missing:
                continue
            account, url = str(record.get("account", "")), web_url(str(record.get("url", "")))
            said = get_text_list(missing, "and")
            found.append(
                Finding(
                    rule=UNGRANTED_RULE,
                    subject=node.id,
                    part=account,
                    claim=f"Its installation on {account} does not grant {said}",
                    severity=Tone.ATTENTION,
                    explanation="GitHub refuses each token that asks for them.",
                    evidence=(("Account", account), ("Not granted", said)),
                    primary=opens("Open the installation's settings", url) if url else None,
                    fixes=(Do("Review and accept the App's requested permissions there."),),
                )
            )
    return tuple(found)


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        RULE,
        "App requests HQ did not make",
        Tone.ATTENTION,
        others_spent,
        gathered=True,
        operator_action="Delete every App key on GitHub that is not HQ's, then rotate HQ's.",
        no_help_reason="GitHub lists the App's keys only on its settings page.",
        bars={Tone.ATTENTION: "something besides HQ spends the App's requests in an hour"},
    ),
    FindingRule(
        WEBHOOK_RULE,
        "App webhook not reaching HQ",
        Tone.ATTENTION,
        webhook,
        gathered=True,
        operator_action="Fix what the failed delivery's answer names, and tick each event HQ takes, in the App's settings.",
        no_help_reason="HQ reads the App's settings and never changes them.",
        bars={Tone.ATTENTION: "the App's newest webhook deliveries failed, or it is not sent an event HQ takes"},
        clears="a delivery succeeds and the App is subscribed to every event HQ takes",
    ),
    FindingRule(
        UNREACHED_RULE,
        "Repository the App cannot reach",
        Tone.ATTENTION,
        unreached,
        gathered=True,
        operator_action="Choose the repository in the App's installation settings, or install the App on its account.",
        no_help_reason="Only the account's owner chooses what an installation covers, on GitHub.",
        bars={Tone.ATTENTION: "HQ acts on a repository no installation of its App covers"},
        clears="an installation of the App covers every repository HQ acts on",
    ),
    FindingRule(
        UNGRANTED_RULE,
        "Permission the App's installation does not grant",
        Tone.ATTENTION,
        ungranted,
        gathered=True,
        operator_action="Accept the App's requested permissions in the installation's settings.",
        no_help_reason="Only the account's owner accepts an App's permissions, on GitHub.",
        bars={Tone.ATTENTION: "an installation grants less than the App is registered with"},
        clears="every installation grants each permission the App is registered with",
    ),
)
