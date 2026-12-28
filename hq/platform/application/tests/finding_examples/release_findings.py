from datetime import timedelta

from django.utils import timezone

from hq.platform.core.models import ServerError

from . import Ago, Example, Examples, Raised, ago, on

KIND = "github.repository"
SOURCE = "https://github.com/example/hq"
LIVE = "a" * 40
EARLIER = "b" * 40


def deployment(sha: str, outcome: str, ended: Ago, *, state: str = "success") -> dict:
    """A deployment to production as the GitHub reading records one."""

    return {
        "environment": "production",
        "sha": sha,
        "created_at": ago(hours=ended.age.total_seconds() / 3600 + 0.1),
        "state": state,
        "url": f"{SOURCE}/actions/runs/9",
        "outcome": outcome,
        "ended_at": ended,
        "image": f"ghcr.io/example/hq/composition@sha256:{sha[:64]}",
    }


def failed(*pages: tuple[str, timedelta]) -> None:
    """A request HQ failed on each page, that long ago."""

    for index, (path, age) in enumerate(pages):
        ServerError.objects.create(
            error_id=f"example-{index}",
            request_id=f"example-{index}",
            path=path,
            exception="builtins.RuntimeError",
            traceback="",
            occurred_at=timezone.now() - age,
        )


def hq(
    *deployments: dict,
    errors: tuple[tuple[str, timedelta], ...] = (),
    raises=(),
) -> Example:
    """HQ built from example/hq, production's deployments newest first, the
    requests it failed."""

    record = {
        "connection_ref": "github",
        "repository": "example/hq",
        "url": SOURCE,
        "default_branch": "main",
        "head": {"sha": LIVE},
        "deployments": list(deployments),
    }
    return Example(
        readings={KIND: (record,)},
        given=lambda: failed(*errors),
        settings={"SEVERINO_HQ_SOURCE": SOURCE},
        raises=raises,
    )


CLEAN = deployment(LIVE, "live", ago(hours=2))
CHECK_FAILED = deployment(LIVE, "live-check-failed", ago(hours=2))
# A deploy that never went live leaves production on the release before it.
NOT_DEPLOYED = deployment(LIVE, "not-deployed", ago(hours=1), state="failure")
EARLIER_CLEAN = deployment(EARLIER, "live", ago(days=2), state="inactive")
EARLIER_CHECK_FAILED = deployment(EARLIER, "live-check-failed", ago(days=2), state="inactive")

EXAMPLES = (
    Examples(
        "release-check-failed",
        fires=(
            hq(
                CHECK_FAILED,
                raises=(
                    Raised(
                        on("Release aaaaaaa"),
                        evidence=(("Went live", "2\N{NO-BREAK SPACE}hours ago"),),
                    ),
                ),
            ),
        ),
        # Only the release production runs is told of: one replaced since, or one that never went live, is not.
        quiet=(hq(CLEAN, EARLIER_CHECK_FAILED), hq(NOT_DEPLOYED, EARLIER_CLEAN)),
    ),
    Examples(
        "release-server-errors",
        fires=(
            hq(
                CLEAN,
                errors=(
                    ("/infrastructure/topology/", timedelta(hours=1)),
                    ("/infrastructure/topology/", timedelta(minutes=30)),
                    ("/domains/example.com/mail/", timedelta(minutes=10)),
                    ("/search/", timedelta(hours=3)),
                ),
                raises=(
                    Raised(
                        on("Release aaaaaaa", "3 server errors since it went live"),
                        evidence=(("/infrastructure/topology/", "2 errors"), ("/domains/example.com/mail/", "1 error")),
                        primary=("Open errors", f"/hq/releases/{LIVE}/#errors"),
                    ),
                ),
            ),
        ),
        # Errors from before it went live, and errors with no release live.
        quiet=(
            hq(CLEAN, errors=(("/search/", timedelta(hours=3)),)),
            hq(NOT_DEPLOYED, errors=(("/search/", timedelta(minutes=5)),)),
        ),
    ),
)
