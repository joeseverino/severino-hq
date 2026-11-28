"""HQ's releases: production's deployments as GitHub keeps them, each with
what HQ read of itself once it went live (``release_snapshots``), read as the
``releases`` resource and drawn on its pages under ``/hq/``.

Nothing about a release is copied into HQ but that snapshot: its commit, when,
how it ended and who approved it are the GitHub reading's, so they are never
older than the last read.
"""

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from typing import Annotated, Any, TypedDict

from hq.platform.core.models import ReleaseSnapshot, ServerError

from . import deploy_outcomes, release_pages, release_timeline
from .answer_fields import DateTime, PageUrl, PullUrl
from .describe import Describe
from .entity_links import web_url
from .integration_specs import DetailRead, ListRead, ResourceSpec
from .moments import moment
from .projection import iso, page_of
from .record_errors import RecordNotFound
from .release_snapshots import TIMED, ReleaseReadings, UnitRun, loaded
from .release_verdicts import Verdict, VerdictRecord, verdict
from .resources import EmptyQuery
from .routes import reverse
from .security import Capability
from .ui import LineChart, line_chart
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
    outcome_said: Annotated[str, Describe("How it ended, in a few words: Live, Not deployed.")]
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
    verdict: VerdictRecord


class UnitRunRecord(TypedDict):
    unit: Annotated[str, Describe("The unit's name, as systemd has it.")]
    result: Annotated[str, Describe("How its last run ended, in systemd's word; empty while it had not run.")]
    started_at: Annotated[str | None, Describe("When its last run started; null where it was read running, or unread.")]
    ended_at: Annotated[str | None, Describe("When its last run ended; null where it has not run.")]
    seconds: Annotated[float | None, Describe("How long its last run took; null without both ends.")]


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


class ReleaseLink(TypedDict):
    """A release by its commit, as ``link`` names one."""

    commit: Annotated[str, Describe("The release's commit, in full.")]
    short: Annotated[str, Describe("Its commit, short.")]
    url: PageUrl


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
    history: Annotated[
        list[HistoryRecord], Describe("Each release production ran whose readings HQ kept, newest first.")
    ]


class HistoryRecord(ReleaseLink):
    """One release production ran, as HQ read itself once it went live."""

    went_live_at: Annotated[str, DateTime(), Describe("When it went live, an ISO 8601 date-time.")]
    memory: Annotated[int | None, Describe("Bytes its container used; null unread.")]
    cpu_percent: CpuShare
    units: Annotated[dict[str, float], Describe("How long each timed unit's last run took, in seconds, by unit.")]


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

    def find(self, commit: str) -> Mapping[str, Any] | None:
        """The newest deployment whose commit is ``commit``, or starts with it."""

        return next((item for item in self.deployments if commit and _sha(item).startswith(commit)), None)


def _sha(deployment: Mapping[str, Any] | None) -> str:
    return str((deployment or {}).get("sha") or "")


def _deployed(deployment: Mapping[str, Any]) -> release_timeline.Deployed:
    """A deployment as the timeline reads it: what production ran after it, and when its deploy said so."""

    at = moment(deployment.get("ended_at")) or moment(deployment.get("created_at"))
    return release_timeline.Deployed(_sha(deployment), deploy_outcomes.production(deployment), at)


def timeline() -> Timeline:
    """Production's deployments, as the GitHub reading last held them."""

    found = repository(hq_self.own_container())
    return Timeline(tuple(found.releases), web_url(found.url)) if found is not None else Timeline()


def live() -> Mapping[str, Any] | None:
    """The release production runs: the newest of its deployments that went
    live, None before one has or while a deploy since left it unknown."""

    line = timeline()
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


def _item(deployment: Mapping[str, Any], found: Verdict, kept: Collection[str], source: str) -> dict[str, Any]:
    commit = _sha(deployment)
    return {
        "commit": commit,
        "url": reverse("releases:detail", args=[commit]),
        "commit_url": f"{source}/commit/{commit}" if source else "",
        "subject": str(deployment.get("subject") or ""),
        "pull_request": _pull(deployment),
        "outcome": str(deployment.get("outcome") or ""),
        "outcome_said": deploy_outcomes.said(deployment).words,
        "check_failed": bool(deployment.get("check_failed")),
        "state": str(deployment.get("state") or ""),
        "created_at": str(deployment.get("created_at") or ""),
        "ended_at": deployment.get("ended_at") or None,
        "run_url": web_url(deployment.get("url")),
        "approved_by": str(deployment.get("approved_by") or ""),
        "image": str(deployment.get("image") or ""),
        "readings_kept": commit in kept,
        "verdict": found.record,
    }


def _snapshots(commits: Collection[str]) -> dict[str, ReleaseReadings]:
    return {snapshot.commit: loaded(snapshot) for snapshot in ReleaseSnapshot.objects.filter(commit__in=commits)}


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
    errors = _errors(line)
    return page_of(
        [
            _item(deployment, _verdict(line, deployment, snapshots, errors), snapshots, line.source)
            for deployment in line.deployments
        ]
    )


def get_release(commit: str) -> dict[str, Any]:
    """One release by its commit, or the prefix of one, beside the release
    production ran before it, and the history of every release HQ read."""

    line = timeline()
    deployment = line.find(commit)
    if deployment is None:
        raise RecordNotFound("No release of HQ GitHub keeps is that commit.")
    snapshots = _snapshots([_sha(item) for item in line.deployments])
    found = _item(deployment, _verdict(line, deployment, snapshots, _errors(line)), snapshots, line.source)
    taken = snapshots.get(found["commit"])
    before = line.before(deployment)
    earlier = _sha(before)
    window = line.window(deployment)
    return {
        **found,
        "readings": _readings(taken),
        "pages": release_pages.rows(taken, snapshots.get(earlier)),
        "pages_unread": taken.pages_unread if taken is not None else "",
        "verified": [dict(step) for step in deployment.get("verified") or ()],
        "previous": {**link(before), "readings": _readings(snapshots.get(earlier))} if before is not None else None,
        "live_from": iso(window[0]) if window is not None else None,
        "live_until": iso(window[1]) if window is not None else None,
        # A commit deployed again is one release: its newest deployment.
        "history": [
            _history(item, snapshots[sha])
            for sha, item in {_sha(item): item for item in reversed(line.deployments)}.items()
            if deploy_outcomes.went_live(item) and sha in snapshots
        ][::-1],
    }


def errors_while_live(release: Mapping[str, Any]) -> Any:
    """The requests HQ failed while ``release`` was live, newest first, as a
    query of ``ServerError``; none for a release that never went live."""

    began, until = moment(release.get("live_from")), moment(release.get("live_until"))
    if began is None:
        return ServerError.objects.none()
    found = ServerError.objects.filter(occurred_at__gt=began)
    return found.filter(occurred_at__lte=until) if until is not None else found


def _history(deployment: Mapping[str, Any], taken: ReleaseReadings) -> dict[str, Any]:
    return {
        **link(deployment),
        "went_live_at": iso(_deployed(deployment).at),
        "memory": taken.memory,
        "cpu_percent": taken.cpu_percent,
        "units": {run.unit: took.total_seconds() for run in taken.units if (took := run.took) is not None},
    }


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
    }


def _run(run: UnitRun) -> dict[str, Any]:
    took = run.took
    return {
        "unit": run.unit,
        "result": run.result,
        "started_at": iso(run.started_at),
        "ended_at": iso(run.ended_at),
        "seconds": took.total_seconds() if took is not None else None,
    }


# ----- The release page's history ---------------------------------------------


def charts(release: Mapping[str, Any]) -> tuple[LineChart, ...]:
    """Each reading across the releases HQ read, this one marked."""

    history = release["history"]
    mark = next(
        (
            (day, release["commit"][:7])
            for item in history
            if item["commit"] == release["commit"] and (day := _day(item))
        ),
        None,
    )
    marks = (mark,) if mark is not None else ()

    def series(label: str, slot: int, value: Any) -> tuple[str, tuple[tuple[date, float], ...], int]:
        points = tuple(
            (day, float(figure)) for item in history if (day := _day(item)) and (figure := value(item)) is not None
        )
        return label, points, slot

    return (
        line_chart(
            "Memory",
            "Its container's memory once each release went live.",
            (series("Memory", 1, lambda item: item["memory"] / 1_048_576 if item["memory"] is not None else None),),
            unit="MB",
            marks=marks,
            in_order=True,
        ),
        line_chart(
            "CPU",
            "Its CPU from start to its reading, as a share of one core.",
            (series("CPU", 1, lambda item: item["cpu_percent"]),),
            unit="%",
            marks=marks,
            in_order=True,
        ),
        line_chart(
            "Unit runs",
            "How long each timed unit's last run took once each release went live.",
            tuple(
                series(unit, slot, lambda item, unit=unit: item["units"].get(unit))
                for slot, unit in enumerate(TIMED, 1)
            ),
            unit="s",
            marks=marks,
            in_order=True,
        ),
    )


def _day(item: Mapping[str, Any]) -> datetime | None:
    return moment(item["went_live_at"])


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
