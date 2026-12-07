"""Findings about the GitHub App itself: who else spends its hourly
allowance, whether its webhook reaches HQ, and whether its installations
cover every repository HQ acts on.

GitHub records nothing readable when a leaked App key is used for reads, so
what others spent of the hour is the one sign there is (docs/Security.md).
HQ is never dialed, so GitHub's delivery log is the one place a delivery the
events Worker refused, or never received, shows.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations import stored_record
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
from .display_words import Code
from .entity_links import web_url
from .facts import records_for_connection
from .findings.model import Finding, FindingEstate, FindingRule, opens
from .findings.steps import ByHand, Do, Why, Yours
from .github_public import repository_key
from .labels import capfirst, lower_first, say
from .moments import moment, when, when_at
from .plugins import installed_plugins
from .quoted import Quoted
from .tone import Tone
from .ui import counted, ended

RULE = "github-others-spent"
WEBHOOK_RULE = "github-webhook"

# GitHub's own command for a private key's fingerprint, from "Managing private
# keys for GitHub Apps": what the App's settings list beside each key.
FINGERPRINT_COMMAND = "openssl rsa -in PATH_TO_PEM_FILE -pubout -outform DER | openssl sha256 -binary | openssl base64"

STEPS = (
    Do(
        "Open the App's settings on GitHub and count the keys under Private keys. Each one listed can sign for the App.",
        label="Count the App's keys",
    ),
    ByHand(
        "Compute the fingerprint of HQ's key, and compare it with the ones GitHub lists.",
        FINGERPRINT_COMMAND,
        Why.OTHER_MACHINE,
        notes=(
            "HQ's GitHub App connection page shows this fingerprint beside the App's name.",
            "GitHub lists no key through its API, so only its settings page can say how many there are.",
        ),
    ),
    Do(
        "Delete every key that is not HQ's. Then rotate HQ's: generate a new key, store it with "
        "mise run wire-github-app, and delete the old one.",
        notes=("A token issued under the old key lasts up to an hour after the key is deleted.",),
        label="Delete the other keys",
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
                    gist=f"{capfirst(between)}; usually at most {OTHERS_SPENT_ATTENTION:,} an hour.",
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


def _last_delivery(record: Mapping[str, Any]) -> str:
    """How the newest failed delivery was answered, for what event, and when."""

    newest = stored_record(WEBHOOK_KIND, record, WebhookRecord).newest or Delivery(event="")
    answer = f"{newest.status_code or ''} {newest.status}".strip()
    return say(
        t"The last delivery {t'returned {Quoted(answer)}' if answer else 'got no response'}"
        t"{t' for {Code(newest.event)}, {when(newest.delivered_at)}' if newest.event else ''}."
    )


def _webhook(record: Mapping[str, Any], subject: str) -> Finding | None:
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
            ("Delivered", when(newest.delivered_at)),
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
        gist=_last_delivery(record) if failing else "",
        evidence=tuple(facts),
        primary=opens("Open the App's settings", settings) if settings else None,
        fixes=(
            *(
                (Do(f"Tick {events} under Subscribe to events, then save.", label="Tick the missing events"),)
                if missing
                else ()
            ),
            *(
                (
                    Do(
                        "Read the failed delivery's response under Advanced, in Recent Deliveries.",
                        label="Read the failed delivery",
                    ),
                )
                if failing
                else ()
            ),
        ),
    )


def webhook(estate: FindingEstate) -> tuple[Finding, ...]:
    """A GitHub App whose newest webhook deliveries failed, or that is not
    subscribed to an event HQ takes from it (``INBOUND``)."""

    found = (
        _webhook(record, node.id)
        for node in estate.nodes()
        if node.kind == "connection" and node.provider == PROVIDER
        for record in records_for_connection(WEBHOOK_KIND, node.connection_ref)
    )
    return tuple(finding for finding in found if finding is not None)


UNREACHED_RULE = "github-unreached"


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
                    gist=ended(f"Named by {lower_first(by)}"),
                    evidence=(("Repository", name), ("Named by", by)),
                    primary=primary,
                    fixes=(Do(ended(f"Choose {name} {where}"), label="Choose the repository"),),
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
        remedy=Yours(
            Do("Delete every App key on GitHub that is not HQ's, then rotate HQ's.", label="Delete the other App keys"),
            "GitHub lists the App's keys only on its settings page.",
        ),
        bars={Tone.ATTENTION: "something besides HQ spends the App's requests in an hour"},
    ),
    FindingRule(
        WEBHOOK_RULE,
        "App webhook not reaching HQ",
        Tone.ATTENTION,
        webhook,
        gathered=True,
        remedy=Yours(
            Do(
                "Fix the error the failed delivery returned, and tick each event HQ takes in the App's settings.",
                label="Fix the failed delivery",
            ),
            "HQ reads the App's settings and never changes them.",
        ),
        bars={Tone.ATTENTION: "the App's newest webhook deliveries failed, or it is not sent an event HQ takes"},
        clears="a delivery succeeds and the App is subscribed to every event HQ takes",
    ),
    FindingRule(
        UNREACHED_RULE,
        "Repository the App cannot reach",
        Tone.ATTENTION,
        unreached,
        gathered=True,
        remedy=Yours(
            Do(
                "Choose the repository in the App's installation settings, or install the App on its account.",
                label="Choose the repository",
            ),
            "Only the account's owner can choose which repositories an installation covers.",
        ),
        bars={Tone.ATTENTION: "HQ acts on a repository no installation of its App covers"},
        clears="an installation of the App covers every repository HQ acts on",
    ),
)
