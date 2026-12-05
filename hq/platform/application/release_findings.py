"""Findings about the release of HQ that production runs: what to check once
it went live, where no other rule says it.

A unit that failed, a deploy that failed verification, one on its way or
waiting on a reviewer each have their own rule (``findings.unit``,
``findings.repository``, ``deploy_flow``); these read what only the
release says: how its deploy ended, the pages that failed since, and the
pages its rehearsal on production's copy drew heavier than the release
before's.
"""

from collections.abc import Mapping
from typing import Any

from django.db.models import Count, Min
from django.utils.text import get_text_list

from . import release_measures
from .action_links import ActionLink, read_link
from .findings.model import Finding, FindingEstate, FindingRule, opens
from .findings.steps import Do, Yours
from .moments import moment, when
from .routes import reverse
from .tone import Tone
from .ui import counted, ended
lazy from . import releases

CHECK_FAILED = "release-check-failed"
SERVER_ERRORS = "release-server-errors"
HEAVIER = "release-pages-heavier"
# How many failed pages a finding names, each with its count, before it counts the rest.
MOST_NAMED = 4


def _short(release: Mapping[str, Any]) -> str:
    return str(release.get("sha") or "")[:7]


def _page(release: Mapping[str, Any]) -> str:
    return reverse("releases:detail", args=[str(release.get("sha") or "")])


def _subject(release: Mapping[str, Any]) -> ActionLink:
    """The release a finding is about, which is no node of the topology."""

    return read_link("subject", f"Release {_short(release)}", _page(release))


def _failed_checks(release: Mapping[str, Any]) -> str:
    """The checks its deploy ran that did not pass, by name, where the deploy recorded them."""

    failed = [str(step.get("name")) for step in release.get("verified") or () if step.get("conclusion") != "success"]
    return ended(f"Failed: {get_text_list(failed, 'and')}") if failed else ""


def _check_failed(estate: FindingEstate) -> tuple[Finding, ...]:
    release = releases.live()
    if release is None or not release.get("check_failed"):
        return ()
    return (
        Finding(
            rule=CHECK_FAILED,
            subject="",
            part=str(release.get("sha") or ""),
            claim="Went live with a check failed",
            subject_link=_subject(release),
            severity=Tone.ATTENTION,
            gist=_failed_checks(release),
            evidence=(("Went live", when(release.get("ended_at"))),),
            since=moment(release.get("ended_at")),
        ),
    )


def _server_errors(_estate: FindingEstate) -> tuple[Finding, ...]:
    release = releases.live()
    if release is None:
        return ()
    found = releases.get_release(str(release.get("sha") or ""))
    pages = list(
        releases.errors_while_live(found)
        .values("path")
        .annotate(errors=Count("pk"), first=Min("occurred_at"))
        .order_by("-errors", "path")
    )
    if not pages:
        return ()
    total = sum(page["errors"] for page in pages)
    named = pages[:MOST_NAMED]
    others = len(pages) - len(named)
    return (
        Finding(
            rule=SERVER_ERRORS,
            subject="",
            part=str(release.get("sha") or ""),
            claim=f"{counted(total, 'server error', 'server errors')} since it went live",
            subject_link=_subject(release),
            severity=Tone.ATTENTION,
            gist=ended(
                get_text_list(
                    [f"{counted(page['errors'], 'error')} on {page['path'] or 'HQ'}" for page in named]
                    + ([counted(others, "other page")] if others else []),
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


def _heavier(page: Mapping[str, Any]) -> str:
    """Each measure the page moved the worse way, in the release's own words."""

    return get_text_list([change["said"] for change in page["moved"] if change["worse"]], "and")


def _pages_heavier(_estate: FindingEstate) -> tuple[Finding, ...]:
    release = releases.live()
    if release is None:
        return ()
    commit = str(release.get("sha") or "")
    heavier = [(page["page"], grew) for page in releases.get_release(commit)["pages"] if (grew := _heavier(page))]
    if not heavier:
        return ()
    named = heavier[:MOST_NAMED]
    others = len(heavier) - len(named)
    return (
        Finding(
            rule=HEAVIER,
            subject="",
            part=commit,
            claim=f"{counted(len(heavier), 'page')} heavier than the release before",
            subject_link=_subject(release),
            severity=Tone.ATTENTION,
            gist=ended(f"On {named[0][0]}: {named[0][1]}")
            if len(heavier) == 1
            else ended(f"On {get_text_list([page for page, _grew in named], 'and')}"),
            evidence=(*named, *((("Other pages", counted(others, "page")),) if others else ())),
            since=moment(release.get("ended_at")),
            count=len(heavier),
        ),
    )


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        CHECK_FAILED,
        "Releases live with a check failed",
        Tone.ATTENTION,
        _check_failed,
        remedy=Yours(
            Do(
                "Read the failed check in the Deploy run's log on GitHub, then fix what it names.",
                label="Read the Deploy run's log",
            ),
            "HQ reads that a check failed, not which.",
        ),
        bars={Tone.ATTENTION: "the release production runs went live with a check failed"},
        clears="a release goes live with every check passing",
        domain="hq.self",
        gathered=True,
    ),
    FindingRule(
        SERVER_ERRORS,
        "Server errors since a release",
        Tone.ATTENTION,
        _server_errors,
        remedy=Yours(
            Do("Read each error's traceback in Errors, then fix what raised it.", label="Read each error's traceback"),
            "HQ keeps what was raised, not why.",
        ),
        bars={Tone.ATTENTION: "a page answered with a server error since the release production runs went live"},
        clears="a release goes live and no page has answered with a server error since",
        domain="hq.errors",
        gathered=True,
    ),
    FindingRule(
        HEAVIER,
        "Pages heavier than the release before",
        Tone.ATTENTION,
        _pages_heavier,
        remedy=Yours(
            Do(
                "Open the release's pages, then cut what each heavier page's new queries or bytes draw.",
                label="Open the release's pages",
            ),
            "HQ measures what a page cost, not which change made it cost more.",
        ),
        bars={
            Tone.ATTENTION: (
                "a page of the release production runs makes more queries in its rehearsal than in the release "
                f"before's, or draws more than {release_measures.GROWTH} more bytes, once or per row"
            )
        },
        clears=(
            f"no page of the release production runs makes more queries or draws more than {release_measures.GROWTH} more bytes "
            "than in the release before's rehearsal, or the release before had no page measured"
        ),
        domain="hq.self",
        gathered=True,
    ),
)
