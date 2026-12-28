"""Findings about the release of HQ that production runs: what to check once
it went live, where no other rule says it.

A unit that failed, a deploy that refused an unsigned image, one on its way or
waiting on a reviewer each have their own rule (``findings.unit``,
``findings.repository``, ``deploy_flow``); these read what only the
release says: how its deploy ended, and the pages that failed since.
"""

from django.db.models import Count, Min
from django.utils.text import get_text_list

from hq.domains.control_plane.observations.github import Deployment

from .action_links import ActionLink, read_link
from .findings.model import Finding, FindingEstate, FindingRule, Level, opens
from .findings.steps import Do, Yours
from .labels import short_commit
from .moments import when
from .routes import reverse
from .tone import Tone
from .ui import counted, ended
lazy from . import releases

CHECK_FAILED = "release-check-failed"
SERVER_ERRORS = "release-server-errors"
# How many failed pages a finding names, each with its count, before it counts the rest.
MOST_NAMED = 4


def _page(release: Deployment) -> str:
    return reverse("releases:detail", args=[release.sha])


def _subject(release: Deployment) -> ActionLink:
    """The release a finding is about, which is no node of the topology."""

    return read_link("subject", f"Release {short_commit(release.sha)}", _page(release))


def _check_failed(estate: FindingEstate) -> tuple[Finding, ...]:
    release = releases.live()
    if release is None or not release.check_failed:
        return ()
    return (
        Finding(
            part=release.sha,
            subject_link=_subject(release),
            evidence=(("Went live", when(release.ended_at)),),
            since=release.ended_at,
        ),
    )


def _server_errors(_estate: FindingEstate) -> tuple[Finding, ...]:
    release = releases.live()
    if release is None:
        return ()
    found = releases.judged(release.sha).item
    total = found["verdict"]["server_errors"]
    if not total:
        return ()
    pages = list(
        releases.errors_while_live(found)
        .values("path")
        .annotate(errors=Count("pk"), first=Min("occurred_at"))
        .order_by("-errors", "path")
    )
    named = pages[:MOST_NAMED]
    others = len(pages) - len(named)
    return (
        Finding(
            part=release.sha,
            claim=f"{counted(total, 'server error', 'server errors')} since it went live",
            subject_link=_subject(release),
            gist=ended(
                get_text_list(
                    [f"{counted(page['errors'], 'error')} on {page['path'] or 'HQ'}" for page in named]
                    + ([counted(others, "other page", "other pages")] if others else []),
                    "and",
                )
            ),
            evidence=(
                *((page["path"] or "HQ", counted(page["errors"], "error")) for page in named),
                *((("Other pages", counted(others, "page")),) if others else ()),
            ),
            since=min(page["first"] for page in pages),
            primary=opens("Open errors", f"{_page(release)}#errors"),
            count=total,
        ),
    )


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        CHECK_FAILED,
        "Releases live with a check failed",
        (Level(Tone.ATTENTION, "the release production runs went live with a check failed"),),
        _check_failed,
        claim="Went live with a check failed",
        remedy=Yours(
            Do("Read the failed check in the Deploy run's log on GitHub, then fix it.", label="Read deploy log")
        ),
        clears="a release goes live with every check passing",
        domain="hq.self",
        gathered=True,
        tools=("github_app",),
    ),
    FindingRule(
        SERVER_ERRORS,
        "Server errors since a release",
        (Level(Tone.ATTENTION, "a page answered with a server error since the release production runs went live"),),
        _server_errors,
        remedy=Yours(Do("Read each error's traceback in Errors, then fix its cause.", label="Read tracebacks")),
        clears="a release goes live and no page has answered with a server error since",
        domain="hq.errors",
        gathered=True,
    ),
)
