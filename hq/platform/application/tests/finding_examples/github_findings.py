from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.provider_adapters import INBOUND
from hq.domains.control_plane.provider_adapters.github import granting
from hq.platform.core.testing import connection, declare

from ...findings.steps import Do
from ...inventory import record_inventory
from . import AT, Example, Examples, Raised, Says, on

# What HQ takes from the App, by the name each is ticked under: GitHub lists
# neither of the two it sends every App among an App's events.
TAKEN = {event.partition(".")[0] for event in INBOUND["github_app"].events} - {
    "installation",
    "installation_repositories",
}

RESETS = AT + timedelta(minutes=50)


def swept(*sweeps: tuple[int, int, int], resets=(), raises: tuple[Says, ...] = ()) -> Example:
    """A GitHub App's installation swept at each (minute, used, spent): when
    the sweep started, what GitHub counted, and what the sweep itself spent."""

    def given() -> None:
        connection("github_app", "example-app", manages=True)
        for index, (minute, used, spent) in enumerate(sweeps):
            record = {
                "connection_ref": "example-app",
                "installation": 7,
                "account": "example",
                "limit": 5000,
                "used": used,
                "remaining": 5000 - used,
                "resets_at": (resets[index] if index < len(resets) else RESETS).isoformat(),
                "started_at": (AT - timedelta(minutes=30) + timedelta(minutes=minute)).isoformat(),
                "spent": spent,
            }
            record_inventory({"github.allowance": {"ok": True, "records": [record]}})

    return Example(given=given, raises=raises)


# A push the events Worker refused, and the attempt before it, as GitHub's
# delivery log says them, newest first.
FAILED = [
    {
        "guid": "0b989ba4-242f-11e5-81e1-c7b6966d2516",
        "event": "push",
        "status": "Unauthorized",
        "status_code": 401,
        "delivered_at": (AT - timedelta(minutes=10 + 5 * index)).isoformat(),
    }
    for index in range(2)
]
# A push the events Worker took a moment ago, which may still be on its way.
ACCEPTED = {
    "guid": "58474f00-b361-11eb-836d-0e4f3503ccbe",
    "event": "push",
    "status": "Accepted",
    "status_code": 202,
    "delivered_at": (AT - timedelta(minutes=1)).isoformat(),
}


def hooked(raises: tuple[Says, ...] = (), *, stored: tuple[str, ...] = (), **said: Any) -> Example:
    """The App's webhook subscribed to every event HQ takes, nothing in its
    delivery log yet, with ``said`` over that and HQ holding the events of
    ``stored`` guids."""

    def given() -> None:
        connection("github_app", "example-app", manages=True)
        for guid in stored:
            InboundEvent.objects.create(
                provider="github_app",
                event="push",
                delivery_id=guid,
                source=InboundSource.WORKER,
                received_at=timezone.now(),
                outcome=InboundOutcome.APPLIED,
            )
        record = {
            "connection_ref": "example-app",
            "app": "example-hq",
            "owner": "example",
            "events": sorted(TAKEN),
            **said,
        }
        record_inventory({"github.webhook": {"ok": True, "records": [record]}})

    return Example(given=given, raises=raises)


# GitHub's settings page for the example installation.
INSTALLATION_URL = "https://github.com/settings/installations/7"


def installed(deploys: str = "example/hq", *, raises: tuple[Says, ...] = (), **said: Any) -> Example:
    """HQ deploying from ``deploys``, and the App installed on the example
    account, covering example/hq and granting what HQ asks of it, with
    ``said`` over that."""

    def given() -> None:
        connection("github_app", "example-app", manages=True)
        declare("delivery", "github.delivery", {"repository": deploys})
        record = {
            "connection_ref": "example-app",
            "installation": 7,
            "account": "example",
            "app": "example-hq",
            "url": INSTALLATION_URL,
            "repositories": ["example/hq", "example/web"],
            "permissions": granting(credential_permissions("github_app", manages=True)),
            **said,
        }
        record_inventory({"github.installation": {"ok": True, "records": [record]}})

    return Example(given=given, raises=raises)


EXAMPLES = (
    Examples(
        "github-others-spent",
        fires=(
            # Past what the pipeline takes within one hour.
            swept(
                (0, 100, 40),
                (5, 140 + 700, 40),
                (10, 880 + 400, 40),
                raises=(on("GitHub App", "Something besides HQ spent 1,100 GitHub requests on example"),),
            ),
        ),
        quiet=(
            # Up to the usual most.
            swept((0, 100, 40), (5, 140 + 999, 40)),
            # A first sweep has nothing to judge against.
            swept((0, 3000, 40)),
            # A reset between two sweeps leaves the pair unjudged.
            swept((0, 100, 40), (60, 4000, 40), resets=(RESETS, RESETS + timedelta(hours=1))),
        ),
    ),
    Examples(
        "github-webhook",
        fires=(
            hooked(
                deliveries=[ACCEPTED, *FAILED],
                raises=(
                    Raised(
                        on("GitHub App", "1 webhook delivery never reached HQ"),
                        evidence=(
                            ("Answer", "401 Unauthorized"),
                            ("Event", "push"),
                            ("Delivered", "10\xa0minutes ago"),
                        ),
                        steps=(
                            Do(
                                "Read the delivery's response under Advanced, in Recent Deliveries.",
                                label="Read delivery",
                            ),
                        ),
                        primary=("Open events", "/infrastructure/events/"),
                    ),
                ),
            ),
            # Subscribed to some of what HQ takes, so set up, and missing the rest.
            hooked(
                events=[
                    "push",
                    "workflow_run",
                    "check_suite",
                    "pull_request",
                    "deployment_status",
                    "merge_group",
                    "dependabot_alert",
                    "code_scanning_alert",
                    "secret_scanning_alert",
                    "workflow_job",
                ],
                raises=(
                    Raised(
                        on("GitHub App", "The GitHub App does not send deployment_review"),
                        steps=(
                            Do(
                                "Tick deployment_review under Subscribe to events, then save.",
                                label="Tick events",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(
            hooked(),
            # Answered a moment ago, or stored after a redelivery by hand.
            hooked(deliveries=[ACCEPTED, *FAILED], stored=(FAILED[0]["guid"],)),
            # An App never pointed at HQ is not set up.
            hooked(events=["installation"]),
        ),
    ),
    Examples(
        "github-unreached",
        fires=(
            # The deploy repository, left out of the installation that covers its account.
            installed(
                repositories=["example/web"],
                raises=(
                    Raised(
                        on("GitHub App", "Cannot reach example/hq"),
                        evidence=(("Repository", "example/hq"), ("Named by", "HQ deploys")),
                        steps=(Do("Choose example/hq under Repository access, then save.", label="Choose repository"),),
                        primary=("Open the installation's settings", INSTALLATION_URL),
                    ),
                ),
            ),
            # On an account the App is not installed on.
            installed(
                "other/hq",
                raises=(
                    Raised(
                        on("GitHub App", "Cannot reach other/hq"),
                        steps=(Do("Choose other/hq when installing the App on other.", label="Choose repository"),),
                        primary=("Install the App", "https://github.com/apps/example-hq/installations/new"),
                    ),
                ),
            ),
        ),
        quiet=(
            installed(),
            # Spelled as GitHub would not, the same repository.
            installed("Example/HQ"),
        ),
    ),
)
