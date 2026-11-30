from datetime import timedelta
from typing import Any

from hq.domains.control_plane.provider_adapters import INBOUND
from hq.platform.core.testing import connection, declare

from ...findings.steps import Do
from ...inventory import record_inventory
from . import AT, Example, Examples, Raised, Says, on

# What HQ takes from the App, by the name each is ticked under.
TAKEN = {event.partition(".")[0] for event in INBOUND["github_app"].events}

RESETS = AT + timedelta(minutes=50)


def swept(*sweeps: tuple[int, int, int], resets=(), raises: tuple[Says, ...] = ()) -> Example:
    """A GitHub App's installation swept at each (minute, used, spent): when
    the sweep started, what GitHub counted, and what the sweep itself spent."""

    def given() -> None:
        connection("github_app", "example-app")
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


# A delivery the events Worker refused, as GitHub's delivery log says it.
FAILED = {
    "event": "push",
    "status": "Unauthorized",
    "status_code": 401,
    "delivered_at": (AT - timedelta(minutes=10)).isoformat(),
}


def hooked(raises: tuple[Says, ...] = (), **said: Any) -> Example:
    """The App's webhook subscribed to every event HQ takes, its newest
    delivery a success, with ``said`` over that."""

    def given() -> None:
        connection("github_app", "example-app")
        record = {
            "connection_ref": "example-app",
            "app": "example-hq",
            "owner": "example",
            "events": sorted(TAKEN),
            "deliveries": 3,
            "newest": {**FAILED, "status": "Accepted", "status_code": 202},
            "failing": 0,
            **said,
        }
        record_inventory({"github.webhook": {"ok": True, "records": [record]}})

    return Example(given=given, raises=raises)


# GitHub's settings page for the example installation.
INSTALLATION_URL = "https://github.com/settings/installations/7"


def installed(
    deploys: str = "example/hq", *, raises: tuple[Says, ...] = (), lacks: dict[str, str] | None = None, **said: Any
) -> Example:
    """HQ deploying from ``deploys``, and the App installed on the example
    account, covering example/hq and granting what it is registered with but
    ``lacks``, with ``said`` over that."""

    def given() -> None:
        from ...github_findings import registered

        connection("github_app", "example-app")
        declare("delivery", "github.delivery", {"repository": deploys})
        record = {
            "connection_ref": "example-app",
            "installation": 7,
            "account": "example",
            "app": "example-hq",
            "url": INSTALLATION_URL,
            "repositories": ["example/hq", "example/web"],
            "permissions": {**registered(), **(lacks or {})},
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
                failing=2,
                newest=FAILED,
                raises=(
                    Raised(
                        on("GitHub App", "2 webhook deliveries to HQ failed"),
                        evidence=(
                            ("Answer", "401 Unauthorized"),
                            ("Event", "push"),
                            ("Delivered", "10\xa0minutes ago"),
                        ),
                        steps=(Do("Read the failed delivery's answer under Advanced, in Recent Deliveries."),),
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
                        steps=(Do("Tick deployment_review under Subscribe to events, then save."),),
                    ),
                ),
            ),
        ),
        quiet=(
            hooked(newest={**FAILED, "status": "Accepted", "status_code": 202}),
            # An App never pointed at HQ is not set up.
            hooked(events=["installation"], deliveries=0, newest=None),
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
                        steps=(Do("Choose example/hq under Repository access, then save."),),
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
                        steps=(Do("Choose other/hq when installing the App on other."),),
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
    Examples(
        "github-ungranted",
        fires=(
            installed(
                lacks={"deployments": "read"},
                raises=(
                    Raised(
                        on("GitHub App", "Its installation on example does not grant deployments write"),
                        evidence=(("Account", "example"), ("Not granted", "deployments write")),
                        primary=("Open the installation's settings", INSTALLATION_URL),
                    ),
                ),
            ),
        ),
        quiet=(
            installed(),
            # More than registered.
            installed(lacks={"administration": "write"}),
        ),
    ),
)
