"""HQ's deploy, declared as a sequence (``sequences.SequenceSpec``): what is
on its way to production, the run that signs it, the rehearsal on a copy of
production's data, the approval GitHub's required reviewer gives, the image's
signature root's hq-host verifies, the deploy and the production HQ reads
after it. Each step is read from a record HQ already keeps: the
delivery the controller reports (``github.delivery``, each extension's
pinned and running commit and its stage), the repository's reading (the
runs held for a reviewer, production's deployments) and the host's record of
each rehearsal (``host.rehearsal``). HQ only shows the approval; GitHub
alone takes it."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalState, ManagedResource
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, Deployment
from hq.domains.control_plane.observations.host import (
    PROVIDER as HOST,
    REHEARSAL_FAILED,
    REHEARSAL_KIND,
    REHEARSAL_RUNNING,
    HostRehearsalRecord,
)
from hq.domains.control_plane.provider_adapters.github import KIND

from . import deploy_outcomes
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .conditions import DEGRADED, REPORTED, held_since
from .deploy_outcomes import NOT_APPROVED
from .findings.steps import Do, Yours
from .freshness import record_age
from .github_estate import WAITING_RULE, WAITING_SERIOUS_AFTER, Repository, repository_for
from .github_public import repository_key
from .labels import lower_first, prose, say, short_commit
from .moments import Span, moment
from .rehearsal_words import CHECKS, REFUSAL, found
from .sequence_steps import OPEN, UNLESS_STALLED, Step
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec
from .ui import counted, ended
lazy from .estate import subject_link
lazy from .facts import kept_by
lazy from .findings.model import FindingEstate, matter_key
lazy from .paths import reads_whole
lazy from .read_requests import waits
lazy from .references import Kind

if TYPE_CHECKING:
    from .workflow_contracts import ActionLink

# How long a deploy may run before that is a problem.
STALLED_AFTER = timedelta(minutes=30)
# The controller's stage of an extension behind production (github_delivery.go,
# stage), and HQ's own of a run that ended before it recorded a release.
_STARTING, _RUNNING, _WAITING, _ENDED = "not_started", "running", "waiting", "ended"
_UNSIGNED = "unsigned"
WAITING = Read(Standing(IDLE))


@dataclass(frozen=True)
class Deploy:
    """HQ's deploys as one record holds them, and the repository it deploys from."""

    record: ManagedResource
    repository: Repository | None

    @cached_property
    def behind(self) -> tuple[Mapping[str, Any], ...]:
        """Each extension whose pinned commit production does not run yet."""

        items = (self.record.status or {}).get("extensions") or ()
        return tuple(
            item
            for item in items
            if isinstance(item, Mapping) and item.get("pinned") and item.get("pinned") != item.get("running")
        )

    @cached_property
    def stage(self) -> Mapping[str, Any] | None:
        """The least advanced of ``behind``: one whose run ended first, then one held, running, not started."""

        order = (_ENDED, _WAITING, _RUNNING, _STARTING)
        ranked = sorted(self.behind, key=lambda item: order.index(s) if (s := item.get("stage_state")) in order else 0)
        return ranked[0] if ranked else None

    @cached_property
    def standing(self) -> str:
        """Where ``stage`` stands. A run that ended and recorded no deployment
        signed nothing: no pull request proved its commit, or signing failed."""

        stage = self.stage or {}
        state, url = str(stage.get("stage_state") or ""), stage.get("run_url")
        recorded = self.repository is None or any(each.url == url for each in self.repository.releases)
        return _UNSIGNED if state == _ENDED and not recorded else state

    @cached_property
    def held(self) -> Mapping[str, Any] | None:
        """The newest run GitHub holds for a reviewer."""

        runs = sorted(self.repository.waiting if self.repository else (), key=lambda run: run.get("created_at") or "")
        return runs[-1] if runs else None

    @property
    def unended(self) -> Deployment | None:
        """Production's newest deployment while its deploy has not ended."""

        newest = next(iter(self.repository.releases), None) if self.repository else None
        return newest if newest is not None and not newest.ended else None

    @property
    def going(self) -> bool:
        """Whether anything is on its way to production."""

        return bool(self.behind or self.held or self.unended)

    @property
    def started(self) -> datetime | None:
        """When what is on its way set out: the held run's start, else when
        production fell behind, else when its release was recorded."""

        if self.held is not None:
            return moment(self.held.get("created_at"))
        if self.behind:
            return held_since(self.record.conditions, DEGRADED)
        return self.unended.created_at if self.unended else None

    @property
    def turned_down(self) -> Deployment | None:
        """Production's newest deployment where its reviewer turned it down: a
        choice, never a failure. Production stays as it was until the next merge."""

        newest = next(iter(self.repository.releases), None) if self.repository else None
        return newest if newest is not None and newest.outcome == NOT_APPROVED else None

    @cached_property
    def release(self) -> Deployment | None:
        """Production's deployment of what is on its way, since it set out;
        the last one while nothing is on its way. One nobody approved is
        neither, nor one a newer release took the place of."""

        every = self.repository.releases if self.repository else ()
        releases = tuple(each for each in every if each.outcome != NOT_APPROVED)
        if not self.going:
            return next(iter(releases), None)
        started = self.started
        return next((each for each in releases if started and each.created_at and each.created_at >= started), None)

    @cached_property
    def approved(self) -> Deployment | None:
        """``release`` once its reviewer approved it, as its status says;
        None while it waits for one."""

        release = self.release
        return None if release is None or release.awaiting else release

    @cached_property
    def rehearsal(self) -> HostRehearsalRecord | None:
        """The host's record of the rehearsal of the image ``release`` deploys."""

        image = self.release.image if self.release else ""
        return kept_by(HostRehearsalRecord, "image").get(image) if image else None

    @property
    def reviewed(self) -> bool:
        """Whether production's environment names a required reviewer."""

        return self.repository.reviewed if self.repository else False


def _merged(deploy: Deploy) -> Read:
    if deploy.behind:
        parts = tuple(
            Step(
                str(item.get("plugin", "")),
                Standing(
                    DONE,
                    f"Runs {short_commit(item.get('running'))}",
                    word=say(t"{short_commit(item.get('pinned'))} pinned"),
                ),
                by=GITHUB,
            )
            for item in deploy.behind
        )
        return Read(Standing(DONE, word=counted(len(parts), "extension", "extensions")), parts)
    subject, sha = _carrying(deploy)
    set_out = deploy.release.created_at if deploy.release else None
    return Read(Standing(DONE, subject, word=short_commit(sha) or "Merged", ended=set_out))


def _compose(deploy: Deploy) -> Read | None:
    stage = deploy.stage
    if stage is None:
        return None
    state, url, since = deploy.standing, str(stage.get("run_url") or ""), deploy.started
    if deploy.held is not None or deploy.release is not None or state in (_WAITING, _ENDED):
        return Read(Standing(DONE, word="Done", ended=deploy.release.created_at if deploy.release else None))
    if state == _STARTING:
        return Read(Standing(IDLE, since=since, word="Not started"))
    if state == _RUNNING:
        return Read(Standing(RUNNING, since=since, url=url))
    return Read(Standing(FAILED, str(stage.get("stage", "")), word="Failed", url=url))


def _approval(deploy: Deploy) -> Read | None:
    if (release := deploy.approved) is not None:
        by = release.approved_by
        return Read(Standing(DONE, word=f"Approved by {by}" if by else "Approved", url=release.url))
    if (run := deploy.held) is not None:
        since = moment(run.get("created_at"))
        environments = run.get("environments") or ()
        wait = next(
            (
                environment.get("wait_minutes") or 0
                for environment in (deploy.repository.environments if deploy.repository else ())
                if environment.get("name") in environments
            ),
            0,
        )
        note = f"To {', '.join(environments)}" if environments else ""
        standing = Standing(QUEUED, note, since=since, word=ApprovalState.PENDING, url=str(run.get("url") or ""))
        return Read(standing, until=since + timedelta(minutes=wait) if since and wait else None)
    stage = deploy.stage or {}
    url = str(stage.get("run_url") or "")
    if deploy.standing == _ENDED:
        # Its deployment says whether its reviewer turned it down.
        return Read(Standing(IDLE, word="Not approved" if deploy.turned_down else "Not deployed", url=url))
    # The repository unread, only the controller's stage of the delivery says it waits.
    if deploy.standing == _WAITING:
        return Read(
            Standing(QUEUED, str(stage.get("stage", "")), since=deploy.started, word=ApprovalState.PENDING, url=url)
        )
    return WAITING if deploy.reviewed else None


def _signature(deploy: Deploy) -> Read | None:
    """What root's hq-host found of the image's signature, once its deploy's outcome says."""

    release = deploy.approved
    if release is None:
        return WAITING if deploy.going else None
    verified = deploy_outcomes.signature_verified(release)
    if verified is None:
        return None
    return Read(Standing(DONE, word="Verified") if verified else Standing(FAILED, word="Refused"))


def _failed_check(rehearsal: HostRehearsalRecord) -> str:
    """The first check that failed ``rehearsal`` and what it found."""

    failed = (each for each in rehearsal.checks if not each.held)
    return next((f"{CHECKS[each.name].title}: {lower_first(found(each.outcome))}" for each in failed), "")


def _rehearse(deploy: Deploy) -> Read | None:
    """The rehearsal of the release. A failure before anyone is asked refuses
    nothing, since the approved deploy runs it again: it is the reviewer's to
    read, and a failed deploy only once the deploy ended on it."""

    release = deploy.release
    if release is None:
        # Asked for already, or turned down, its approval says so by itself.
        asked = deploy.held or deploy.standing in (_WAITING, _ENDED)
        return WAITING if deploy.going and not asked else None
    if (rehearsal := deploy.rehearsal) is None:
        # Read on the host's next pass. One not read by the time its approval is
        # asked for holds nothing back, and a deploy that ended without one never rehearsed.
        return None if release.awaiting or release.ended or not reads_whole((REHEARSAL_KIND,)) else WAITING
    parts = tuple(
        Step(CHECKS[each.name].title, Standing(DONE if each.held else FAILED, word=found(each.outcome)), by=HOST)
        for each in rehearsal.checks
    )
    result = rehearsal.result
    if result == REHEARSAL_RUNNING:
        return Read(Standing(RUNNING, since=release.began or release.created_at), parts)
    if result == REHEARSAL_FAILED:
        refused = _failed_check(rehearsal)
        if not release.ended or deploy_outcomes.went_live(release):
            return Read(Standing(DONE, refused), parts)
        return Read(Standing(FAILED, refused, word="Failed", url=release.url), parts)
    return Read(Standing(DONE, word="Passed"), parts)


def _deploy(deploy: Deploy) -> Read | None:
    release = deploy.approved
    if release is None:
        return WAITING if deploy.going else None
    url = release.url
    if deploy_outcomes.went_live(release):
        word, _tone = deploy_outcomes.said(release, reviewed=deploy.reviewed)
        return Read(Standing(DONE, word=word, url=url, ended=release.state_at))
    if release.ended:
        # Said as the step failed, and what production runs after it as its sentence.
        declared = deploy_outcomes.outcome(release) or {}
        return Read(Standing(FAILED, str(declared.get("description") or ""), url=url, ended=release.state_at))
    if not release.deploying:
        # Approved, before its run marks the deploy begun.
        return WAITING
    return Read(Standing(RUNNING, since=release.began, url=url))


def _production(deploy: Deploy) -> Read:
    if deploy.going:
        return Read(Standing(IDLE))
    return Read(Standing(DONE, word="Current", ended=deploy.release.state_at if deploy.release else None))


def _carried(deploy: Deploy) -> str:
    """What is on its way, by its commits: each extension's pinned one, else the run's."""

    shas = [str(item.get("pinned")) for item in deploy.behind]
    return " ".join(shas) or _carrying(deploy)[1] or deploy.record.key


def _carrying(deploy: Deploy) -> tuple[str, str]:
    """The subject and commit of what is on its way: its release's, else the held run's commit."""

    if deploy.release is not None:
        return deploy.release.subject, deploy.release.sha
    return "", str((deploy.held or {}).get("sha") or "")


def _mends(step: Step) -> Yours:
    """What a person does about a deploy that failed or stalled at ``step``."""

    if step.title == REHEARSAL.title and step.standing.word == "Failed":
        return Yours(Do("Fix the change that failed the check, then merge it. Production is as it was.", label=OPEN))
    return Yours(Do("See where the deploy failed.", label=OPEN))


ON_ITS_WAY = Finds(
    "deploy-running",
    "Deploys in progress",
    remedy=Yours(UNLESS_STALLED),
    clears="the deploy reaches production",
    under_way="a deploy is on its way to production",
    failed=f"a run failed or took longer than {Span(STALLED_AFTER)}",
    mends=_mends,
    notice=_carried,
)

MERGED = StepSpec("Merged", _merged, GITHUB, stalls_after=STALLED_AFTER)
COMPOSE = StepSpec("Compose", _compose, GITHUB, stalls_after=STALLED_AFTER, finds=ON_ITS_WAY)
REHEARSAL = StepSpec("Rehearsal", _rehearse, HOST, stalls_after=STALLED_AFTER, finds=ON_ITS_WAY)
APPROVAL = StepSpec(
    "Approval",
    _approval,
    GITHUB,
    stalls_after=WAITING_SERIOUS_AFTER.value,
    finds=WAITING_RULE,
)
SIGNATURE = StepSpec("Signature", _signature, HOST, finds=ON_ITS_WAY, asked=APPROVAL)
DEPLOY = StepSpec("Deploy", _deploy, GITHUB, stalls_after=STALLED_AFTER, finds=ON_ITS_WAY)
PRODUCTION = StepSpec("Production", _production, GITHUB, asked=DEPLOY)

# The example estate's one delivery.
_DELIVERY = "delivery"

DEPLOYS = SequenceSpec(
    "deploy",
    (MERGED, COMPOSE, REHEARSAL, APPROVAL, SIGNATURE, DEPLOY, PRODUCTION),
    about=lambda _deploy: "Deploy",
    record=KIND,
    subject=lambda filed: Deploy(filed.record, repository_for(str((filed.record.spec or {}).get("repository", "")))),
    stands_on=lambda deploy: (
        record_age(deploy.record),
        deploy.repository.reading if deploy.repository is not None else None,
    ),
    finds=ON_ITS_WAY,
    # Production behind what main pins, as its reconcile and its reading each say it.
    explains=frozenset({REPORTED}),
    examples={
        "held": Example("deploy-held", _DELIVERY, APPROVAL, QUEUED),
        "composing": Example("deploy-running", _DELIVERY, COMPOSE, RUNNING, row="wait"),
        "not-composed": Example("deploy-failed", _DELIVERY, COMPOSE, FAILED, row="do"),
        "not-rehearsed": Example("deploy-rehearsal-failed", _DELIVERY, REHEARSAL, FAILED, row="do"),
        "deploying": Example("deploy-approved-late", _DELIVERY, DEPLOY, RUNNING, row="wait"),
        "live": Example("deploy-live", _DELIVERY),
    },
)

RULES = DEPLOYS.rules()


def deploy_holding(run: Mapping[str, Any]) -> ActionLink | None:
    """The page of the deploy that ``run`` holds for its reviewer; None for a run that is no deploy of HQ's."""

    held = (key for key, deploy in DEPLOYS.now().items() if (deploy.held or {}).get("id") == run.get("id"))
    return next((subject_link(Kind.RESOURCE, key) for key in held), None)


def refusal_expected(run: Mapping[str, Any]) -> str:
    """What approving ``run`` comes to where the release it holds failed its
    rehearsal, and at which check; "" where it passed or HQ holds no record of it."""

    for deploy in DEPLOYS.now().values():
        release, rehearsal = deploy.release, deploy.rehearsal
        if release is None or rehearsal is None or (deploy.held or {}).get("id") != run.get("id"):
            continue
        if release.sha == run.get("sha") and rehearsal.result == REHEARSAL_FAILED:
            return prose("Its rehearsal failed.", ended(_failed_check(rehearsal)), REFUSAL)
    return ""


def failed_on(estate: FindingEstate, head: str, runs: tuple[str, ...]) -> tuple[str, ...]:
    """The finding of each deploy that failed and is what fails a
    repository's ``head``, by its key: every run failing there (``runs``) is
    the deploy's, or, where none is, the head is a commit it carries, which
    HQ's own check on it reports as not deployed."""

    records = estate.by_key()
    causes = []
    for key, deploy in DEPLOYS.now().items():
        lines = DEPLOYS.raised(key, deploy)
        if lines is None or not lines.failed or not isinstance(lines.finds, Finds) or key not in records:
            continue
        release = (deploy.release,) if deploy.release else ()
        ran = {str(each.get("run_url") or "") for each in deploy.behind} | {each.url for each in release}
        carried = {str(each.get("pinned") or "") for each in deploy.behind} | {each.sha for each in release}
        ran, carried = ran - {""}, carried - {""}
        if (set(runs) <= ran) if runs else head in carried:
            placed = records[key].placed
            causes.append(matter_key(lines.finds.rule, placed["subject"], placed["part"]))
    return tuple(causes)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows HQ's infrastructure declares."""

    return (DEPLOYS,)


def deploys_from(repository: str, *, under_way: bool = False) -> bool:
    """Whether HQ is deployed from ``repository``; with ``under_way``, only
    while an extension's pinned commit is not live yet, or a read that may
    find one is owed."""

    key = repository_key(repository)
    found = [
        Deploy(record, None)
        for record in ManagedResource.objects.filter(kind=KIND)
        if repository_key(str((record.spec or {}).get("repository", ""))) == key
    ]
    return any(not under_way or deploy.behind or waits((KIND,), timezone.now()) for deploy in found)


def deploy_from(repository: str) -> ActionLink | None:
    """Where the deploy from ``repository`` stands, as its finding leads
    with it (``SequenceSpec.opens``); None where no deploy HQ reads is from it."""

    found = (key for key, deploy in DEPLOYS.now().items() if deploy.repository and deploy.repository.name == repository)
    return DEPLOYS.opens(key) if (key := next(found, None)) else None
