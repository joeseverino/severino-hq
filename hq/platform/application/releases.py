"""HQ's releases: production's deployments as GitHub keeps them, each with
what HQ read of itself once it went live (``release_snapshots``), read as the
``releases`` resource and drawn on its pages under ``/hq/``.

Nothing about a release is copied into HQ but that snapshot: its commit, when,
how it ended and who approved it are the GitHub reading's, so they are never
older than the last read. A release older than any that reading holds is
known by its snapshot alone, which keeps when it went live and its subject.
"""

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import Annotated, Any, TypedDict

from hq.platform.core.models import ReleaseSnapshot, ServerError

from . import deploy_outcomes, release_pages, release_timeline
from .answer_fields import DateTime, PageUrl, PullTitle, PullUrl
from .describe import Describe
from .entity_links import web_url
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .moments import moment
from .projection import iso, page_of
from .record_errors import RecordNotFound
from .release_measures import MEASURES, Testbed, totals
from .release_snapshots import KeptRelease, loaded
from .release_verdicts import Verdict, VerdictRecord, verdict
from .resources import EmptyQuery
from .routes import reverse
from .security import Capability
lazy from . import hq_self
lazy from .hq_context.release_part import repository

RELEASES = "releases"


class PullRecord(TypedDict):
    number: Annotated[int, Describe("Its number on GitHub.")]
    title: PullTitle
    url: PullUrl


class ReleaseItem(TypedDict):
    """One release of HQ: a deployment to production, as GitHub records it."""

    commit: Annotated[str, Describe("The commit it released, in full.")]
    url: PageUrl
    commit_url: Annotated[str, Describe("The commit on GitHub; empty where HQ's source is not known.")]
    subject: Annotated[str, Describe("Its commit's subject line; empty where GitHub's reading holds none.")]
    pull_request: Annotated[
        PullRecord | None, Describe("The pull request that merged its commit; null where none did.")
    ]
    outcome: Annotated[
        str, Describe("The outcome its deploy reported, as deploy/outcomes.json names it; empty for none.")
    ]
    outcome_said: Annotated[str, Describe("How it ended, in a few words: Live, Replaced, Not deployed.")]
    check_failed: Annotated[bool, Describe("Whether a check its deploy ran failed.")]
    state: Annotated[str, Describe("Its deployment's latest state on GitHub: success, inactive once replaced.")]
    created_at: Annotated[str, DateTime(), Describe("When its deploy began, an ISO 8601 date-time.")]
    ended_at: Annotated[
        str | None, Describe("When its deploy reported how it ended, an ISO 8601 date-time; null before.")
    ]
    run_url: Annotated[str, Describe("The Deploy run that released it, on GitHub.")]
    approved_by: Annotated[str, Describe("The GitHub login that approved its run; empty where none did.")]
    image: Annotated[str, Describe("The digest-pinned image it deployed.")]
    readings_kept: Annotated[bool, Describe("Whether HQ kept what it read of itself once it went live.")]
    replaced: Annotated[bool, Describe("Whether a later deploy settled production since it went live.")]
    retry: Annotated[bool, Describe("Whether it tried again a commit an earlier deploy never put live.")]
    verdict: VerdictRecord


class ExtensionRecord(TypedDict):
    id: Annotated[str, Describe("The extension's id.")]
    version: Annotated[str, Describe("Its version.")]


class MeasurementRecord(TypedDict):
    """One figure of a release, as continuous-benchmarking stores keep one."""

    measure: Annotated[str, Describe("What it measures, by its name (`release_measures.MEASURES`).")]
    subject: Annotated[str, Describe("What it is of: a page's path, a unit, a moment; empty for the release whole.")]
    value: Annotated[float, Describe("Its value, in its unit.")]
    unit: Annotated[
        str, Describe("Its unit in UCUM, such as By for bytes, s for seconds or {query} for a count of queries.")
    ]
    testbed: Annotated[
        str, Describe("Where and how it was taken: rehearsal, production or mac-showcase; compared only within one.")
    ]


class FigureRecord(MeasurementRecord):
    """One figure of a release whole, beside the previous release's on its testbed."""

    previous: Annotated[float | None, Describe("The previous release's, where it took the figure alike; null else.")]


class ReleaseLink(TypedDict):
    """A release by its commit, as ``link`` names one."""

    commit: Annotated[str, Describe("The release's commit, in full.")]
    short: Annotated[str, Describe("Its commit, short.")]
    url: PageUrl


class HistoryRecord(ReleaseLink):
    """One release production ran, as HQ read itself once it went live."""

    went_live_at: Annotated[
        str, DateTime(), Describe("When it went live, or a commit the Mac measured was made; an ISO 8601 date-time.")
    ]
    measurements: Annotated[list[MeasurementRecord], Describe("Each figure of it whole, every page summed.")]


class ReleaseRecord(ReleaseItem):
    """One release whole: its readings beside the previous release's."""

    figures: Annotated[
        list[FigureRecord], Describe("Each figure of it whole, every page summed; empty where nothing was kept.")
    ]
    failed: Annotated[list[str], Describe("Every unit of HQ's that systemd held as failed once it went live.")]
    extensions: Annotated[list[ExtensionRecord], Describe("Each extension its image composed.")]
    pages: Annotated[
        list[release_pages.PageRecord], Describe("Each page its rehearsal drew, by path; empty where none was kept.")
    ]
    pages_unread: Annotated[
        str, Describe("Why no page of its rehearsal was kept; empty where pages were, or nothing was kept.")
    ]
    verified: Annotated[list[dict[str, str]], Describe("Each check its deploy ran before deploying, and its end.")]
    previous: Annotated[ReleaseLink | None, Describe("The release production ran before it; null for none.")]
    live_from: Annotated[str | None, DateTime(), Describe("When it went live; null where it never did.")]
    live_until: Annotated[
        str | None, DateTime(), Describe("When the next release went live; null while it runs or never went live.")
    ]
    history: Annotated[
        list[HistoryRecord],
        Describe("Each release production ran whose readings HQ kept, newest first."),
    ]


@dataclass(frozen=True)
class Timeline:
    """Production's deployments of HQ's own repository, newest first, and the
    repository's address on GitHub, read through ``release_timeline``."""

    deployments: tuple[Mapping[str, Any], ...] = ()
    source: str = ""

    @cached_property
    def line(self) -> tuple[release_timeline.Deployed, ...]:
        return tuple(_deployed(item) for item in self.deployments)

    def of(self, found: release_timeline.Deployed | None) -> Mapping[str, Any] | None:
        return self.deployments[self.line.index(found)] if found is not None else None

    def live_at(self, at: datetime) -> Mapping[str, Any] | None:
        """The release production ran at ``at``."""

        return self.of(release_timeline.live_at(self.line, at))

    def window(self, deployment: Mapping[str, Any]) -> tuple[datetime, datetime | None] | None:
        """When ``deployment`` was live: every instant ``live_at`` gives it."""

        return release_timeline.window(self.line, self.deployments.index(deployment))

    def before(self, deployment: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """The release production ran before ``deployment``, never its own commit."""

        return self.of(release_timeline.before_at(self.line, self.deployments.index(deployment)))

    def redeploys(self, deployment: Mapping[str, Any]) -> bool:
        """Whether ``deployment`` ran again the release production already ran."""

        return release_timeline.redeploys(self.line, self.deployments.index(deployment))

    def retries(self, deployment: Mapping[str, Any]) -> bool:
        """Whether ``deployment`` tried again a commit an earlier deploy never put live."""

        return release_timeline.retries(self.line, self.deployments.index(deployment))

    def replaced(self, deployment: Mapping[str, Any]) -> bool:
        """Whether a deploy since ``deployment`` went live settled production anew."""

        window = self.window(deployment)
        return window is not None and window[1] is not None

    def find(self, commit: str) -> Mapping[str, Any] | None:
        """The newest deployment whose commit is ``commit``, or starts with it."""

        return next((item for item in self.deployments if commit and _sha(item).startswith(commit)), None)


def _sha(deployment: Mapping[str, Any] | None) -> str:
    return str((deployment or {}).get("sha") or "")


def _deployed(deployment: Mapping[str, Any]) -> release_timeline.Deployed:
    """A deployment as the timeline reads it: what production ran after it, and when its deploy said so."""

    at = moment(deployment.get("ended_at")) or moment(deployment.get("created_at"))
    return release_timeline.Deployed(_sha(deployment), deploy_outcomes.production(deployment), at)


def held() -> Timeline:
    """Production's deployments, as the GitHub reading last held them."""

    found = repository(hq_self.own_container())
    return Timeline(tuple(found.releases), web_url(found.url)) if found is not None else Timeline()


def timeline() -> Timeline:
    """Production's deployments, as the GitHub reading last held them, then
    each release older than those that HQ kept a snapshot of."""

    line = held()
    return Timeline(line.deployments + _kept_before(line.deployments), line.source)


def _kept_before(held: tuple[Mapping[str, Any], ...]) -> tuple[Mapping[str, Any], ...]:
    """Each release kept before the oldest ``held``, as a deployment its
    snapshot says: when it went live, its subject, and whether it was deployed."""

    commits = {_sha(item) for item in held}
    oldest = min((at for item in held if (at := _deployed(item).at) is not None), default=None)
    kept = ReleaseSnapshot.objects.values_list(
        "commit", "readings__went_live_at", "readings__subject", "readings__deployed"
    )
    found = [
        {
            "sha": commit,
            "subject": subject or "",
            "state": "inactive",
            "outcome": "not-deployed" if deployed is False else "live",
            "created_at": at,
            "ended_at": at,
        }
        for commit, at, subject, deployed in kept
        if commit not in commits and (went := moment(at)) is not None and (oldest is None or went < oldest)
    ]
    return tuple(sorted(found, key=lambda item: moment(item["ended_at"]), reverse=True))


def live() -> Mapping[str, Any] | None:
    """The release production runs: the newest of its deployments that went
    live, None before one has or while a deploy since left it unknown."""

    # Always one GitHub's reading holds, so no kept release is read.
    line = held()
    return line.of(release_timeline.running(line.line))


def link(deployment: Mapping[str, Any]) -> ReleaseLink:
    """A release as a link to its page: its commit, short, and its address."""

    commit = _sha(deployment)
    return ReleaseLink(commit=commit, short=commit[:7], url=reverse("releases:detail", args=[commit]))


def _pull(deployment: Mapping[str, Any]) -> dict[str, Any] | None:
    pull = deployment.get("pull_request") or {}
    if not pull.get("number"):
        return None
    return {"number": int(pull["number"]), "title": str(pull.get("title") or ""), "url": web_url(pull.get("url"))}


def _item(line: Timeline, deployment: Mapping[str, Any], found: Verdict, kept: Collection[str]) -> dict[str, Any]:
    commit = _sha(deployment)
    source = line.source
    replaced = line.replaced(deployment)
    return {
        "commit": commit,
        "url": reverse("releases:detail", args=[commit]),
        "commit_url": f"{source}/commit/{commit}" if source else "",
        "subject": str(deployment.get("subject") or ""),
        "pull_request": _pull(deployment),
        "outcome": str(deployment.get("outcome") or ""),
        "outcome_said": deploy_outcomes.said({**deployment, "replaced": replaced})[0],
        "check_failed": bool(deployment.get("check_failed")),
        "state": str(deployment.get("state") or ""),
        "created_at": str(deployment.get("created_at") or ""),
        "ended_at": deployment.get("ended_at") or None,
        "run_url": web_url(deployment.get("url")),
        "approved_by": str(deployment.get("approved_by") or ""),
        "image": str(deployment.get("image") or ""),
        "readings_kept": commit in kept,
        "replaced": replaced,
        "retry": line.retries(deployment),
        "verdict": found.record,
    }


def _snapshots(commits: Collection[str]) -> dict[str, KeptRelease]:
    return {snapshot.commit: loaded(snapshot) for snapshot in ReleaseSnapshot.objects.filter(commit__in=commits)}


def _errors(line: Timeline) -> Counter[str]:
    """How many requests HQ failed while each release was live, by its commit."""

    starts = [began for item in line.deployments if (window := line.window(item)) is not None for began in window[:1]]
    if not starts:
        return Counter()
    occurred = ServerError.objects.filter(occurred_at__gt=min(starts)).values_list("occurred_at", flat=True)
    return Counter(_sha(line.live_at(at)) for at in occurred)


def _verdict(
    line: Timeline, deployment: Mapping[str, Any], snapshots: Mapping[str, KeptRelease], errors: Counter[str]
) -> Verdict:
    before = _sha(line.before(deployment))
    commit = _sha(deployment)
    return verdict(
        deploy_outcomes.went_live(deployment),
        snapshots.get(commit),
        before,
        snapshots.get(before),
        server_errors=errors.get(commit, 0),
        redeploy=commit if line.redeploys(deployment) else "",
    )


def list_releases() -> dict[str, Any]:
    """HQ's releases, newest first."""

    line = timeline()
    snapshots = _snapshots([_sha(item) for item in line.deployments])
    errors = _errors(line)
    return page_of(
        [
            _item(line, deployment, _verdict(line, deployment, snapshots, errors), snapshots)
            for deployment in line.deployments
        ]
    )


def history() -> list[dict[str, Any]]:
    """Each release production ran whose readings HQ kept, newest first."""

    line = timeline()
    return _history(line, _snapshots([_sha(item) for item in line.deployments]))


def _history(line: Timeline, snapshots: Mapping[str, KeptRelease]) -> list[dict[str, Any]]:
    # A commit deployed again is one release: its newest deployment.
    return [
        {**link(item), "went_live_at": iso(_deployed(item).at), "measurements": _whole(snapshots[sha])}
        for sha, item in {_sha(item): item for item in reversed(line.deployments)}.items()
        if deploy_outcomes.went_live(item) and sha in snapshots
    ][::-1]


def get_release(commit: str) -> dict[str, Any]:
    """One release by its commit, or the prefix of one, beside the release
    production ran before it, and the history of every release HQ read."""

    line = timeline()
    deployment = line.find(commit)
    if deployment is None:
        raise RecordNotFound("No release of HQ GitHub keeps is that commit.")
    snapshots = _snapshots([_sha(item) for item in line.deployments])
    found = _item(line, deployment, _verdict(line, deployment, snapshots, _errors(line)), snapshots)
    taken = snapshots.get(found["commit"])
    before = line.before(deployment)
    earlier = snapshots.get(_sha(before))
    window = line.window(deployment)
    return {
        **found,
        "figures": _figures(taken, earlier),
        "failed": list(taken.failed) if taken is not None else [],
        "extensions": [each.model_dump() for each in taken.extensions] if taken is not None else [],
        "pages": release_pages.rows(taken, earlier),
        "pages_unread": taken.pages_unread if taken is not None else "",
        "verified": [dict(step) for step in deployment.get("verified") or ()],
        "previous": link(before) if before is not None else None,
        "live_from": iso(window[0]) if window is not None else None,
        "live_until": iso(window[1]) if window is not None else None,
        "history": _history(line, snapshots),
    }


def _whole(taken: KeptRelease) -> list[dict[str, Any]]:
    """A release's figures whole, every page summed, as measurements."""

    return [
        {
            "measure": measure,
            "subject": subject,
            "value": value,
            "unit": MEASURES[measure].unit,
            "testbed": str(testbed),
        }
        for (testbed, measure, subject), value in totals(taken.measurements).items()
    ]


def _figures(taken: KeptRelease | None, before: KeptRelease | None) -> list[dict[str, Any]]:
    """Each figure of ``taken`` whole, beside ``before``'s taken alike."""

    if taken is None:
        return []
    earlier = totals(before.measurements) if before is not None else {}
    return [
        {**figure, "previous": earlier.get((Testbed(figure["testbed"]), figure["measure"], figure["subject"]))}
        for figure in _whole(taken)
    ]


def errors_while_live(release: Mapping[str, Any]) -> Any:
    """The requests HQ failed while ``release`` was live, newest first, as a
    query of ``ServerError``; none for a release that never went live."""

    began, until = moment(release.get("live_from")), moment(release.get("live_until"))
    if began is None:
        return ServerError.objects.none()
    found = ServerError.objects.filter(occurred_at__gt=began)
    return found.filter(occurred_at__lte=until) if until is not None else found


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            RELEASES,
            "Releases",
            "HQ's releases to production, newest first: each commit, how it ended, its Deploy run, who approved"
            " it, and what HQ read of itself once it went live beside the release before it.",
            Capability.READ,
            listing=ListRead(list_releases, EmptyQuery, ReleaseItem),
            detail=DetailRead(get_release, ReleaseRecord),
            identifier="commit",
            web_route="releases:list",
        ),
    )
