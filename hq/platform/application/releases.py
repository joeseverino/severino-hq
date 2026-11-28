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

from . import deploy_outcomes, release_pages, release_timeline, release_trend
from .answer_fields import DateTime, PageUrl, PullUrl
from .describe import Describe
from .entity_links import web_url
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .moments import moment
from .projection import iso, page_of
from .record_errors import RecordNotFound
from .release_reports import Kind
from .release_snapshots import ReleaseReadings, UnitRun, loaded, runs_now
from .release_verdicts import Verdict, VerdictRecord, verdict
from .resources import EmptyQuery
from .routes import reverse
from .security import Capability
lazy from . import hq_self
lazy from .hq_context.release_part import repository

RELEASES = "releases"


type CpuShare = Annotated[float | None, Describe("Its CPU since it started, as a share of one core.")]


class PullRecord(TypedDict):
    number: Annotated[int, Describe("Its number on GitHub.")]
    title: Annotated[str, Describe("Its title.")]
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


class UnitRunRecord(TypedDict):
    unit: Annotated[str, Describe("The unit's name, as systemd has it.")]
    result: Annotated[str, Describe("How its last run ended, in systemd's word; empty while it had not run.")]
    started_at: Annotated[str | None, Describe("When its last run started; null where it was read running, or unread.")]
    ended_at: Annotated[str | None, Describe("When its last run ended; null where it has not run.")]
    seconds: Annotated[float | None, Describe("How long its last run took; null without both ends.")]
    status: Annotated[str, Describe("What it last told systemd of itself: the drift check's verdict line.")]


class RunSinceRecord(UnitRunRecord):
    """A timed unit's last run since its release went live, or, while it
    runs, when the unit runs next."""

    next_at: Annotated[
        str | None, Describe("When its timer next starts it, where it has not run since; null otherwise.")
    ]


class ExtensionRecord(TypedDict):
    id: Annotated[str, Describe("The extension's id.")]
    version: Annotated[str, Describe("Its version.")]


class ReadingsRecord(TypedDict):
    """What HQ read of its own container and units once the release went live."""

    memory: Annotated[int | None, Describe("Bytes its container used, as memory_basis counts them; null unread.")]
    memory_basis: Annotated[str, Describe("How memory was counted.")]
    cpu_percent: CpuShare
    started_at: Annotated[str | None, Describe("When its container started.")]
    runtime_read_at: Annotated[str | None, Describe("When its container was read.")]
    failed: Annotated[list[str], Describe("Every unit of HQ's that systemd held as failed.")]
    units: Annotated[list[UnitRunRecord], Describe("The controller, glance and drift units' last runs.")]
    units_read_at: Annotated[str | None, Describe("When the units were read.")]
    memory_peak: Annotated[int | None, Describe("Bytes its container's cgroup held at most since it started.")]
    rehearsal_memory: Annotated[
        int | None, Describe("Bytes its rehearsal's web container held before the walk of every page.")
    ]
    rehearsal_peak: Annotated[
        int | None, Describe("Bytes its rehearsal's web container held at most, the walk included.")
    ]
    ready_seconds: Annotated[float | None, Describe("Seconds from its rehearsal's web container's start to ready.")]
    extensions: Annotated[list[ExtensionRecord], Describe("Each extension its image composed.")]


class MacReportRecord(TypedDict):
    """The Mac's report a release's readings were imported from."""

    kind: Annotated[str, Describe("history, raw for a release never deployed, or record for another commit's measure.")]
    marks: Annotated[list[str], Describe("What makes it unlike its neighbors, in words.")]
    markdown: Annotated[str, Describe("The report as the Mac wrote it.")]


class ReleaseLink(TypedDict):
    """A release by its commit, as ``link`` names one."""

    commit: Annotated[str, Describe("The release's commit, in full.")]
    short: Annotated[str, Describe("Its commit, short.")]
    url: PageUrl


class HistoryRecord(ReleaseLink):
    """One release production ran, as HQ read itself once it went live."""

    went_live_at: Annotated[
        str, DateTime(), Describe("When it went live, an imported report's commit's time; an ISO 8601 date-time.")
    ]
    pages: Annotated[int | None, Describe("The pages its rehearsal, or the Mac's report, walked; null for none.")]
    measures: Annotated[dict[str, float], Describe("Each measure it kept, by its key (`release_trend.TRENDS`).")]


class PreviousRecord(ReleaseLink):
    readings: Annotated[ReadingsRecord | None, Describe("What HQ read of it; null where nothing was kept.")]


class ReleaseRecord(ReleaseItem):
    """One release whole: its readings beside the previous release's."""

    readings: Annotated[ReadingsRecord | None, Describe("What HQ read of itself; null where nothing was kept.")]
    pages: Annotated[
        list[release_pages.PageRecord], Describe("Each page its rehearsal drew, by path; empty where none was kept.")
    ]
    pages_unread: Annotated[
        str, Describe("Why no page of its rehearsal was kept; empty where pages were, or nothing was kept.")
    ]
    verified: Annotated[list[dict[str, str]], Describe("Each check its deploy ran before deploying, and its end.")]
    previous: Annotated[PreviousRecord | None, Describe("The release production ran before it; null for none.")]
    live_from: Annotated[str | None, DateTime(), Describe("When it went live; null where it never did.")]
    live_until: Annotated[
        str | None, DateTime(), Describe("When the next release went live; null while it runs or never went live.")
    ]
    runs: Annotated[
        list[RunSinceRecord],
        Describe(
            "Each timed unit's last run since it went live; while it runs, each unit yet to run with when it will."
        ),
    ]
    imported: Annotated[MacReportRecord | None, Describe("The Mac's report it was imported from; null for none.")]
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
        "commit", "readings__went_live_at", "readings__subject", "readings__imported__kind"
    )
    found = [
        {
            "sha": commit,
            "subject": subject or "",
            "state": "inactive",
            "outcome": "not-deployed" if kind == Kind.RAW else "live",
            "created_at": at,
            "ended_at": at,
        }
        for commit, at, subject, kind in kept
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


def _snapshots(commits: Collection[str]) -> dict[str, ReleaseReadings]:
    return {snapshot.commit: loaded(snapshot) for snapshot in ReleaseSnapshot.objects.filter(commit__in=commits)}


def _measured(snapshots: Mapping[str, ReleaseReadings]) -> dict[str, ReleaseReadings]:
    """The snapshots HQ took itself: an imported report measured the Mac's
    seed, so no comparison of two releases reads one."""

    return {commit: taken for commit, taken in snapshots.items() if taken.imported is None}


def _errors(line: Timeline) -> Counter[str]:
    """How many requests HQ failed while each release was live, by its commit."""

    starts = [began for item in line.deployments if (window := line.window(item)) is not None for began in window[:1]]
    if not starts:
        return Counter()
    occurred = ServerError.objects.filter(occurred_at__gt=min(starts)).values_list("occurred_at", flat=True)
    return Counter(_sha(line.live_at(at)) for at in occurred)


def _verdict(
    line: Timeline, deployment: Mapping[str, Any], snapshots: Mapping[str, ReleaseReadings], errors: Counter[str]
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
    measured = _measured(snapshots)
    errors = _errors(line)
    return page_of(
        [
            _item(line, deployment, _verdict(line, deployment, measured, errors), snapshots)
            for deployment in line.deployments
        ]
    )


def history() -> list[dict[str, Any]]:
    """Each release production ran whose readings HQ kept, newest first."""

    line = timeline()
    return _history(line, _snapshots([_sha(item) for item in line.deployments]))


def _history(line: Timeline, snapshots: Mapping[str, ReleaseReadings]) -> list[dict[str, Any]]:
    # A commit deployed again is one release: its newest deployment.
    return [
        {**link(item), **release_trend.kept(iso(_deployed(item).at), snapshots[sha])}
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
    measured = _measured(snapshots)
    found = _item(line, deployment, _verdict(line, deployment, measured, _errors(line)), snapshots)
    taken = snapshots.get(found["commit"])
    before = line.before(deployment)
    earlier = _sha(before)
    window = line.window(deployment)
    imported = taken.imported if taken is not None else None
    return {
        **found,
        "readings": _readings(taken),
        "pages": release_pages.rows(measured.get(found["commit"]), measured.get(earlier)),
        "pages_unread": taken.pages_unread if taken is not None else "",
        "verified": [dict(step) for step in deployment.get("verified") or ()],
        "previous": {**link(before), "readings": _readings(snapshots.get(earlier))} if before is not None else None,
        "live_from": iso(window[0]) if window is not None else None,
        "live_until": iso(window[1]) if window is not None else None,
        "runs": _runs_since(taken, window),
        "imported": (
            {
                "kind": imported.kind.value,
                "marks": list(release_trend.marks(snapshots).get(imported.release, ())),
                "markdown": imported.markdown,
            }
            if imported is not None
            else None
        ),
        "history": _history(line, snapshots),
    }


def errors_while_live(release: Mapping[str, Any]) -> Any:
    """The requests HQ failed while ``release`` was live, newest first, as a
    query of ``ServerError``; none for a release that never went live."""

    began, until = moment(release.get("live_from")), moment(release.get("live_until"))
    if began is None:
        return ServerError.objects.none()
    found = ServerError.objects.filter(occurred_at__gt=began)
    return found.filter(occurred_at__lte=until) if until is not None else found


def _readings(taken: ReleaseReadings | None) -> dict[str, Any] | None:
    if taken is None:
        return None
    return {
        "memory": taken.memory,
        "memory_basis": taken.memory_basis,
        "cpu_percent": taken.cpu_percent,
        "started_at": iso(taken.started_at),
        "runtime_read_at": iso(taken.runtime_read_at),
        "failed": list(taken.failed),
        "units": [_run(run) for run in taken.units],
        "units_read_at": iso(taken.units_read_at),
        "memory_peak": taken.memory_peak,
        "rehearsal_memory": taken.rehearsal_memory,
        "rehearsal_peak": taken.rehearsal_peak,
        "ready_seconds": taken.ready_seconds,
        "extensions": [extension.model_dump() for extension in taken.extensions],
    }


def _runs_since(taken: ReleaseReadings | None, window: tuple[datetime, datetime | None] | None) -> list[dict[str, Any]]:
    """Each timed unit's last run since the release went live: as HQ reads its
    units now while it runs, with when each yet to run will; as its snapshot
    kept them once it was replaced."""

    if window is None:
        return []
    began, until = window
    found = runs_now() if until is None else [(run, None) for run in (taken.units if taken else ())]
    return [
        {**_run(run), "next_at": None}
        if run.ended_at is not None and run.ended_at > began
        else {**_run(UnitRun(unit=run.unit)), "next_at": iso(next_at)}
        for run, next_at in found
        if until is None or (run.ended_at is not None and run.ended_at > began)
    ]


def _run(run: UnitRun) -> dict[str, Any]:
    took = run.took
    return {
        "unit": run.unit,
        "result": run.result,
        "started_at": iso(run.started_at),
        "ended_at": iso(run.ended_at),
        "seconds": took.total_seconds() if took is not None else None,
        "status": run.status,
    }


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
