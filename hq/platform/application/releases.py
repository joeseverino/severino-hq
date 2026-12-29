"""HQ's releases: production's deployments as the GitHub reading holds them,
then each older one as HQ kept it when it ended, with what HQ read of itself
once it went live (``release_snapshots``), read as the ``releases`` resource
and drawn on its pages under ``/hq/``; and DORA's delivery measures of them
(dora.dev/guides/dora-metrics), derived on read: how often a release went
live, the share of deploys whose change failed, and how long production took
to recover from one. Change lead time needs each commit's time, which no
deployment carries yet.
"""

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from statistics import median
from typing import Annotated, Any, TypedDict

from hq.domains.control_plane.observations.github import Deployment, WorkflowRunRecord
from hq.platform.core.models import ReleaseSnapshot, ServerError

from . import deploy_outcomes, release_timeline, release_verdicts
from .answer_fields import DateTime, PageUrl, PullTitle, PullUrl
from .answers.page import ResourceCollection
from .describe import Describe, listed
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .labels import short_commit
from .moments import moment
from .projection import iso, page_of, projected
from .record_errors import RecordNotFound
from .release_measures import MEASURES, Testbed
from .release_snapshots import ReleaseReading, charted, deployments, past, readings_of
from .release_verdicts import Verdict, VerdictRecord, verdict
from .resources import EmptyQuery
from .routes import reverse
from .security import Capability
from .tone import Tone
from .ui import ended
from .web_addresses import commit_page, web_url
lazy from . import hq_self
lazy from .hq_context.release_part import repository

RELEASES = "releases"
# How many releases a chart draws.
CHARTED = 100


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
    outcome_tone: Annotated[str, Describe(ended(f"How `outcome_said` is colored: {listed(Tone)}"))]
    check_failed: Annotated[bool, Describe("Whether a check its deploy ran failed.")]
    state: Annotated[str, Describe("Its deployment's latest state on GitHub: success, inactive once replaced.")]
    created_at: Annotated[str, DateTime(), Describe("When its deploy began, an ISO 8601 date-time.")]
    ended_at: Annotated[
        str | None, Describe("When its deploy reported how it ended, an ISO 8601 date-time; null before.")
    ]
    run_url: Annotated[str, Describe("The Deploy run that released it, on GitHub.")]
    approved_by: Annotated[str, Describe("The GitHub login that approved its run; empty where none did.")]
    image: Annotated[str, Describe("The digest-pinned image it deployed.")]
    readings_kept: Annotated[bool, Describe("Whether HQ kept its readings of itself after the release went live.")]
    replaced: Annotated[bool, Describe("Whether a later deploy settled production since it went live.")]
    live_from: Annotated[str | None, DateTime(), Describe("When it went live; null where it never did.")]
    live_until: Annotated[
        str | None, DateTime(), Describe("When the next release went live; null while it runs or never went live.")
    ]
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
        list[release_verdicts.PageRecord], Describe("Each page its rehearsal drew, by path; empty where none was kept.")
    ]
    pages_unread: Annotated[
        str, Describe("Why no page of its rehearsal was kept; empty where pages were, or nothing was kept.")
    ]
    previous: Annotated[ReleaseLink | None, Describe("The release production ran before it; null for none.")]
    history: Annotated[
        list[HistoryRecord],
        Describe(
            f"The {CHARTED} releases production ran last, or around an older one, whose readings HQ kept, newest first."
        ),
    ]


@dataclass(frozen=True)
class Timeline:
    """Production's deployments of HQ's own repository, newest first, the
    repository's address on GitHub, and whether production's environment
    names a reviewer, read through ``release_timeline``."""

    deployments: tuple[Deployment, ...] = ()
    source: str = ""
    reviewed: bool = False

    @cached_property
    def line(self) -> tuple[release_timeline.Deployed, ...]:
        return tuple(_deployed(item) for item in self.deployments)

    @cached_property
    def places(self) -> dict[int, int]:
        """Where each deployment stands, by the object it is: comparing two reads every field of both."""

        return {id(item): at for at, item in enumerate(self.deployments)}

    def of(self, found: release_timeline.Deployed | None) -> Deployment | None:
        return self.deployments[self.line.index(found)] if found is not None else None

    def live_at(self, at: datetime) -> Deployment | None:
        """The release production ran at ``at``."""

        return self.of(release_timeline.live_at(self.line, at))

    def window(self, deployment: Deployment) -> tuple[datetime, datetime | None] | None:
        """When ``deployment`` was live: every instant ``live_at`` gives it."""

        return release_timeline.window(self.line, self.places[id(deployment)])

    def before(self, deployment: Deployment) -> Deployment | None:
        """The release production ran before ``deployment``, never its own commit."""

        return self.of(release_timeline.before_at(self.line, self.places[id(deployment)]))

    def redeploys(self, deployment: Deployment) -> bool:
        """Whether ``deployment`` ran again the release production already ran."""

        return release_timeline.redeploys(self.line, self.places[id(deployment)])

    def retries(self, deployment: Deployment) -> bool:
        """Whether ``deployment`` tried again a commit an earlier deploy never put live."""

        return release_timeline.retries(self.line, self.places[id(deployment)])

    def find(self, commit: str) -> Deployment | None:
        """How the release whose commit is ``commit``, or starts with it, stands (``release_timeline.standing``)."""

        named = next((item.sha for item in self.deployments if commit and item.sha.startswith(commit)), None)
        its = [item for item in self.deployments if item.sha == named]
        return its[release_timeline.standing([_deployed(item) for item in its])] if its else None


def _sha(deployment: Deployment | None) -> str:
    return deployment.sha if deployment is not None else ""


def _deployed(deployment: Deployment) -> release_timeline.Deployed:
    """A deployment on the timeline, with when its deploy said what production ran."""

    return deploy_outcomes.deployed(deployment, deployment.ended_at or deployment.created_at)


@projected
def timeline() -> Timeline:
    """Production's deployments, as the GitHub reading last held them, then
    each older one HQ kept."""

    found = repository(hq_self.own_container())
    held = tuple(found.releases) if found is not None else ()
    kept = [item for row in ReleaseSnapshot.objects.defer("readings") for item in deployments(row)]
    line = (*held, *past(kept, held))
    return Timeline(line, web_url(found.url), found.reviewed) if found is not None else Timeline(line)


def live() -> Deployment | None:
    """The release production runs: the newest of its deployments that went
    live, None before one has or while a deploy since left it unknown."""

    line = timeline()
    return line.of(release_timeline.running(line.line))


def live_run() -> WorkflowRunRecord | None:
    """The workflow run that put the release production runs there, as read
    or told since; None where HQ holds none (``github_estate.Repository.running_run``)."""

    found = repository(hq_self.own_container())
    return found.running_run if found is not None else None


def link(deployment: Deployment) -> ReleaseLink:
    """A release as a link to its page: its commit, short, and its address."""

    commit = _sha(deployment)
    return ReleaseLink(commit=commit, short=short_commit(commit), url=reverse("releases:detail", args=[commit]))


def _pull(deployment: Deployment) -> PullRecord | None:
    pull = deployment.pull_request
    if pull is None or not pull.number:
        return None
    return {"number": pull.number, "title": pull.title, "url": web_url(pull.url)}


def _item(line: Timeline, deployment: Deployment, found: Verdict, kept: Collection[str]) -> ReleaseItem:
    commit = _sha(deployment)
    source = line.source
    began, until = line.window(deployment) or (None, None)
    replaced = until is not None
    said, tone = deploy_outcomes.said(deployment, reviewed=line.reviewed, replaced=replaced)
    return {
        "commit": commit,
        "url": reverse("releases:detail", args=[commit]),
        "commit_url": commit_page(source, commit) if source else "",
        "subject": deployment.subject,
        "pull_request": _pull(deployment),
        "outcome": deployment.outcome,
        "outcome_said": said,
        "outcome_tone": str(tone),
        "check_failed": deployment.check_failed,
        "state": deployment.state,
        "created_at": iso(deployment.created_at) or "",
        "ended_at": iso(deployment.ended_at),
        "run_url": web_url(deployment.url),
        "approved_by": deployment.approved_by,
        "image": deployment.image,
        "readings_kept": commit in kept,
        "replaced": replaced,
        "live_from": iso(began),
        "live_until": iso(until),
        "retry": line.retries(deployment),
        "verdict": found.record,
    }


def _errors(line: Timeline, asked: Collection[Deployment]) -> Counter[datetime | None]:
    """How many requests HQ failed while each of ``asked`` was live, by when it went live."""

    windows = [window for each in asked if (window := line.window(each)) is not None]
    if not windows:
        return Counter()
    failed = ServerError.objects.filter(occurred_at__gt=min(began for began, _until in windows))
    ends = [until for _began, until in windows if until is not None]
    if len(ends) == len(windows):
        failed = failed.filter(occurred_at__lte=max(ends))
    occurred = failed.order_by().values_list("occurred_at", flat=True)
    return Counter(found.at for at in occurred if (found := release_timeline.live_at(line.line, at)) is not None)


def _verdict(
    line: Timeline, deployment: Deployment, readings: Mapping[str, ReleaseReading], errors: Counter[datetime | None]
) -> Verdict:
    before = _sha(line.before(deployment))
    commit = _sha(deployment)
    began, _until = line.window(deployment) or (None, None)
    return verdict(
        deploy_outcomes.went_live(deployment),
        readings.get(commit),
        before,
        readings.get(before),
        server_errors=errors[began],
        redeploy=commit if line.redeploys(deployment) else "",
    )


def list_releases() -> ResourceCollection:
    """HQ's releases, newest first."""

    line = timeline()

    def items(drawn: list[Deployment]) -> list[ReleaseItem]:
        readings = readings_of(*{_sha(each) for item in drawn for each in (item, line.before(item))})
        errors = _errors(line, drawn)
        return [_item(line, each, _verdict(line, each, readings, errors), readings) for each in drawn]

    return page_of(line.deployments, together=items)


def history(commit: str = "") -> list[HistoryRecord]:
    """The ``CHARTED`` releases production ran last, or those around an older
    ``commit``, newest first: each whose readings HQ kept."""

    # A commit deployed again is one release.
    line = timeline()
    stands = {sha: line.find(sha) for sha in dict.fromkeys(item.sha for item in reversed(line.deployments))}
    ran = {sha: item for sha, item in reversed(stands.items()) if item is not None and deploy_outcomes.went_live(item)}
    shas = [*ran]
    at = shas.index(commit) if commit in ran else 0
    readings = charted(*shas[at - CHARTED // 2 if at >= CHARTED else 0 :][:CHARTED])
    return [
        {
            **link(ran[sha]),
            "went_live_at": iso(_deployed(ran[sha]).at) or "",
            "measurements": _whole(readings[sha]),
        }
        for sha in shas
        if sha in readings
    ]


@dataclass(frozen=True, slots=True)
class Judged:
    """One release beside the one production ran before it."""

    item: ReleaseItem
    before: Deployment | None
    taken: ReleaseReading | None
    earlier: ReleaseReading | None


@projected
def judged(commit: str) -> Judged:
    """One release by its commit, or the prefix of one, judged on what HQ kept
    of it and of the one before, and on the requests it failed: no other
    release's readings are read."""

    line = timeline()
    deployment = line.find(commit)
    if deployment is None:
        raise RecordNotFound("No release of HQ is that commit.")
    before = line.before(deployment)
    readings = readings_of(_sha(deployment), _sha(before))
    found = _verdict(line, deployment, readings, _errors(line, [deployment]))
    return Judged(
        _item(line, deployment, found, readings),
        before,
        readings.get(_sha(deployment)),
        readings.get(_sha(before)),
    )


def get_release(commit: str) -> ReleaseRecord:
    """One release by its commit, or the prefix of one, beside the release
    production ran before it, and the history of the releases around it."""

    found = judged(commit)
    taken = found.taken
    return {
        **found.item,
        "figures": _figures(taken, found.earlier),
        "failed": list(taken.failed) if taken is not None else [],
        "extensions": [{"id": each, "version": version} for each, version in taken.extensions]
        if taken is not None
        else [],
        "pages": release_verdicts.rows(taken),
        "pages_unread": taken.pages_unread if taken is not None else "",
        "previous": link(found.before) if found.before is not None else None,
        "history": history(found.item["commit"]),
    }


def _whole(taken: ReleaseReading) -> list[MeasurementRecord]:
    """A release's figures whole, every page summed, as measurements."""

    return [
        {
            "measure": measure,
            "subject": subject,
            "value": value,
            "unit": MEASURES[measure].unit,
            "testbed": str(testbed),
        }
        for (testbed, measure, subject), value in taken.totals.items()
    ]


def _figures(taken: ReleaseReading | None, before: ReleaseReading | None) -> list[FigureRecord]:
    """Each figure of ``taken`` whole, beside ``before``'s taken alike."""

    if taken is None:
        return []
    earlier = before.totals if before is not None else {}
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


# The span each measure is counted over, ending now.
WINDOW = timedelta(days=30)
# A deploy no reviewer approved never tried its change.
UNTRIED = "not-approved"


@dataclass(frozen=True, slots=True)
class Delivery:
    """The deploys that ended within ``WINDOW``: how many went live, how many
    tried a change and how many of those failed, and how long each failure
    took to recover from."""

    live: int
    tried: int
    failed: int
    recoveries: tuple[timedelta, ...]

    @property
    def fail_percent(self) -> float | None:
        return self.failed / self.tried * 100 if self.tried else None

    @property
    def recovery_seconds(self) -> float | None:
        """The median time from a failed deploy to the next clean one."""

        return median(each.total_seconds() for each in self.recoveries) if self.recoveries else None


def _clean(deployment: Deployment) -> bool:
    return deploy_outcomes.outcome(deployment) is not None and deploy_outcomes.went_live(deployment)


def delivery(now: datetime) -> Delivery:
    """HQ's delivery over the ``WINDOW`` before ``now``."""

    ended = sorted(
        (
            (at, deployment)
            for deployment in timeline().deployments
            if (at := deployment.ended_at) is not None and at > now - WINDOW
        ),
        key=lambda pair: pair[0],
    )
    tried = [
        (at, deployment)
        for at, deployment in ended
        if deploy_outcomes.outcome(deployment) is not None and deployment.outcome != UNTRIED
    ]
    failed = [(at, deployment) for at, deployment in tried if deployment.check_failed]
    recoveries = tuple(
        next(later - at for later, deployment in tried if later > at and _clean(deployment))
        for at, _ in failed
        if any(later > at and _clean(deployment) for later, deployment in tried)
    )
    return Delivery(
        live=sum(deploy_outcomes.went_live(deployment) for _, deployment in ended),
        tried=len(tried),
        failed=len(failed),
        recoveries=recoveries,
    )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            RELEASES,
            "Releases",
            "HQ's releases to production, newest first: each commit, its outcome, its Deploy run, who approved"
            " it, and HQ's readings of itself after it went live beside the release before.",
            Capability.READ,
            listing=ListRead(list_releases, EmptyQuery, ReleaseItem),
            detail=DetailRead(get_release, example="95ff09e85485d91b7604d6a7286151f907d01ede"),
            identifier="commit",
            web_route="releases:list",
        ),
    )
