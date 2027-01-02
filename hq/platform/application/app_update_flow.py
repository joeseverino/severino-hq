"""An app update's way from a newer release to running it, declared as a
sequence (``sequences.SequenceSpec``): the pull request Renovate opens, its
checks on GitHub, the approval that is the person's press, the merge on
GitHub, the apply on the host and the health check after it. Each step is
read from the one record that holds it: the repository's reading for the
first two, and for the rest the operation each press queued, filed under the
update's identity."""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from operator import attrgetter
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import UNENDED, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND

from .app_release_runs import SETUPS, after_apply, deployed
from .app_update_approval import APPLY as APPLY_PRESS, APPROVE as APPROVE_PRESS, apply_merged
from .app_update_open import OPEN as OPEN_PRESS, fix_in, proposed
from .app_updates import (
    BRINGS,
    AppUpdate,
    Hold,
    Managed,
    UpdateKind,
    UpdateState,
    head_of,
    managed_by,
    merged_as,
    move_of,
    of_app,
    of_pull,
    placed,
    plan_for,
    state_as,
    update_state,
)
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, UNSTATED, Standing
from .card_items import Answer
from .containers.running import Container, containers
from .containers.state import ContainerState, HealthCheck
from .facts import snapshots_of
from .failure_causes import NO_CAUSE
from .freshness import Freshness, freshness
from .github_estate import CommitChecks, PullChecks, check_state, check_step, repository_for
from .instance_rows import (
    Carried,
    Move,
    Place,
    Said,
    Weighed,
    asked_beside,
    carried,
    handed,
    pull_request,
    refusal,
    released_by,
    steps_said,
)
from .labels import capfirst, dotted, lower_first
from .moments import when_day
from .projection import projected
from .quoted import Quoted
from .routes import reverse
from .sequence_steps import PERSON, Step
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then
from .tone import Tone
from .ui import ended
lazy from .action_links import ActionLink, Press, read_link
lazy from .app_releases import pulls_applied, released_beside
lazy from .app_update_approval import (
    REACHES,
    REFUSED,
    made_in,
    moves_in,
    reached,
    releasing,
    rows_naming,
)
lazy from .resource_operations import OperationAsked, operation_asked
lazy from .work_runs import run_rows, standing_of

if TYPE_CHECKING:
    from .upgrades import Plan
    from .work_runs import WorkRun

# A step waiting on the steps before it.
WAITING = Read(Standing(IDLE))


_OPENING = frozenset({UpdateKind.OPEN, UpdateKind.HELD})
_MOVED = attrgetter("workflow")


def _opening(state: UpdateState) -> bool:
    """Whether its way passes through the approval: one HQ merged keeps the
    steps it went through, and one merged elsewhere has them behind it."""

    asked = _asked(state)
    return state.kind in _OPENING or asked.merge is not None or asked.proposal is not None


@dataclass(frozen=True, slots=True)
class _Asked:
    """The operations filed in an update's instance: the newest merge, at its
    head while its pull request is open and the one that landed once merged,
    the newest apply since, kept however it ended until a newer one, and the
    proposal of a fix. Each is read once as the row every list of work draws (``run``)."""

    merge: OperationRequest | None = None
    apply: OperationRequest | None = None
    proposal: OperationRequest | None = None
    rows: Mapping[str, WorkRun] = field(default_factory=dict)

    def run(self, operation: OperationRequest) -> WorkRun:
        return self.rows[str(operation.pk)]


def _asked(state: UpdateState) -> _Asked:
    if state.row is None:
        return _Asked()
    return _of(state.row, state.update.head if state.update else "", listed=state.action is not None)


@projected
def _of(row: WorkflowInstance, head: str, *, listed: bool) -> _Asked:
    """The work of the open instance ``row`` whose pull request stands at
    ``head``, "" once none does, and whether its container still waits on it."""

    asked = row.runs
    merges = [each for each in asked if each.action == "merge"]
    if head:
        merge = next((each for each in merges if (each.input or {}).get("head_sha") == head), None)
    else:
        landed = next((each for each in merges if each.state == OperationRequest.State.SUCCEEDED), None)
        # One that failed says nothing of a commit someone merged on GitHub.
        merge = landed or next((each for each in merges[:1] if not listed or each.state in UNENDED), None)
    if merge is None and merges and head:
        return _Asked()
    runs = (each for each in asked if each.action == "run")
    apply = next((each for each in runs if not merge or each.created_at >= merge.created_at), None)
    if apply is None and merge is not None and (run := released_by(merge)):
        # The release its machine's setup went on to, filed as a step of that.
        apply = OperationRequest.objects.select_related("approval", "resource").filter(pk=run).first()
    proposal = next((each for each in asked if each.action == "propose"), None)
    found = [each for each in (merge, apply, proposal) if each is not None]
    if not found:
        return _Asked()
    return _Asked(merge, apply, proposal, {row.id: row for row in run_rows(found, asked_beside(*found))})


def _ended_badly(asked: _Asked) -> bool:
    """Whether the newest approval's merge failed, so the person may approve again."""

    return asked.merge is not None and standing_of(asked.run(asked.merge)).state == FAILED


def _kept(state: UpdateState, title: str) -> Read | None:
    """The step ``title`` as it stood when its approval was asked, once its pull request is read no more."""

    kept = carried(state.row).steps if state.row is not None else ()
    step = next((each.step() for each in kept if each.title == title), None)
    return Read(step.standing, step.parts) if step is not None else None


def _pull_request(state: UpdateState) -> Read:
    if (update := state.update) is not None:
        said = str(dotted(update.label, *update.checks_said.waits))
        return Read(Standing(DONE, said, word="Opened", url=update.url, ended=update.opened_at))
    asked = _asked(state)
    if state.row is not None and (kept := _kept(state, PULL_REQUEST.title)) is not None:
        landed = asked.merge is None or not _ended_badly(asked)
        # Closed, it waits for nothing it did as it was approved.
        label = "#" + carried(state.row).names["pull_request"].rpartition("#")[2]
        return Read(replace(kept.standing, note=label, word="Merged" if landed else kept.standing.word), kept.parts)
    if asked.proposal is not None:
        return _proposed(state, asked.proposal, standing_of(asked.run(asked.proposal)))
    if state.kind == UpdateKind.MERGED:
        assert state.managed is not None  # noqa: S101 - a merged update is in a repository HQ manages
        return Read(Standing(DONE, f"In {state.managed.repository}", word="Merged"))
    return Read(state.pull or Standing(IDLE), yours=True)


def _proposed(state: UpdateState, proposal: OperationRequest, stands: Standing) -> Read:
    """A fix's pull request while none is read: its proposal, then the repository read since it."""

    if stands.state != DONE:
        return Read(stands)
    repository = repository_for(state.managed.repository) if state.managed else None
    read_at = repository.observed_at if repository is not None else None
    if (ended := proposal.completed_at) and (read_at is None or read_at < ended):
        return Read(Standing(RUNNING, since=ended, word="Checking…", url=stands.url, run=stands.run))
    return Read(Standing(FAILED, word="Closed", url=stands.url, run=stands.run))


def _checks(state: UpdateState) -> Read:
    if (update := state.update) is None:
        # HQ merges only a head whose checks passed.
        merged = Read(Standing(DONE, word=check_state("success")[0]))
        return _kept(state, CHECKS.title) or (merged if _asked(state).merge is not None else WAITING)
    return checks_read(update.checks, update.checks_said)


def checks_read(on: CommitChecks, checks: PullChecks) -> Read:
    """How the checks ``on`` a pull request's head stand, each a part, as ``checks`` says them."""

    word, at = check_state(said) if (said := on.state) else ("None reported", IDLE)
    parts = tuple(map(check_step, on.runs))
    if checks.why:
        # A failure leads to the page that shows it, unless a part already
        # does: the failing check's run among them. A refusal HQ knows says
        # what is wrong in its words; any other names the failing checks
        # once, beside what they said as written.
        url = "" if any(part.standing.url == checks.run for part in parts) else checks.run
        if (known := checks.refused) is not None:
            return Read(Standing(at, note=known.said, word=word, url=url), parts)
        failing = get_text_list(on.failing, "and")
        stated = Quoted(checks.why) if checks.why != NO_CAUSE else UNSTATED
        return Read(Standing(at, word=f"{word} at {failing}" if failing else word, url=url, stated=stated), parts)
    passed = f"{sum(part.done for part in parts)} of {len(parts)} passed" if parts else ""
    ended = max((run.completed_at for run in on.runs if run.completed_at), default=None)
    return Read(Standing(at, note=passed, word=word, ended=ended), parts)


def _approve(state: UpdateState) -> Read:
    asked = _asked(state)
    if asked.merge is not None and (state.action is None or not _ended_badly(asked)):
        return Read.approved(asked.merge)
    if asked.merge is None and (fixed := _fixed(state)) is not None:
        return fixed
    if state.update is None and asked.proposal is not None:
        # Its press of Fix is its approval.
        return Read.approved(asked.proposal)
    if state.kind != UpdateKind.OPEN:
        return Read(Standing(IDLE), yours=True)
    return _held(state)


def _fixed(state: UpdateState) -> Read | None:
    """The person's step of a fix HQ proposed, which its press of Fix took
    (``app_update_open``): approved while its head is the commit HQ made and
    nothing refused its merge; else stopped, saying why, and theirs to
    approve as it stands. None for any other update."""

    update, row = state.update, state.row
    if update is None or not update.proposed or row is None or (fix := fix_in(row)) is None:
        return None
    if update.head != fix.head:
        return Read(Standing(FAILED, MOVED, word="Stopped"), yours=True)
    if fix.refused is not None:
        return Read(fix.refused, yours=True)
    return Read.approved(fix.asked)


# Why a fix's press merges nothing more, once its branch moved.
MOVED = "Its branch has a newer commit"


def _held(state: UpdateState) -> Read:
    """The person's step, whichever press it takes: what the press does, and
    while something holds it, what clears it in a few words, linked to where
    that is done or shown (the Playbooks page, the run that says why); a login
    a machine refused in its finding's words; and nothing while its pull
    request's checks have not passed, which its Checks step says."""

    approval, update = state.approval, state.update
    if approval.stands is Hold.PLAYBOOK:
        playbooks = reverse("control_plane:playbooks")
        return Read(Standing(IDLE, state.unoffered, word=approval.stands, url=playbooks), yours=True)
    if approval.stands is Hold.LOGIN:
        return Read(Standing(FAILED, state.unoffered, word=approval.stands), yours=True)
    checking = update is not None and update.checks.state != "success"
    word = "" if checking else approval.stands or ""
    url = approval.run.url if approval.held and approval.run else ""
    return Read(Standing(IDLE, approval.said, word=word, url=url), yours=True)


def _merge(state: UpdateState) -> Read:
    asked = _asked(state)
    if (merge := asked.merge) is None:
        return WAITING
    stands = standing_of(asked.run(merge))
    if stands.live:
        return Read(stands)
    if stands.state == DONE:
        return Read(Standing(DONE, word="Done", url=stands.url, run=stands.run, ended=stands.ended))
    result = merge.result or {}
    word, why = REFUSED.get(str((result.get("status") or {}).get("refused") or "")) or (
        "Failed",
        str(result.get("message") or ""),
    )
    why = why or "GitHub gave no reason"
    return Read(Standing(FAILED, note=why, word=word, url=stands.url, run=stands.run, ended=stands.ended))


def _apply(state: UpdateState) -> Read | None:
    asked = _asked(state)
    if asked.apply is None:
        if (refused := refusal(asked.merge)) is not None:
            return Read(refused, yours=True)
        if state.action is not None and state.kind == UpdateKind.MERGED:
            return _held(state)
        merged = asked.merge if asked.merge is not None and handed(asked.merge).get(SETUPS) else None
        ended = merged.completed_at if merged is not None else None
        return Read(Standing(QUEUED, since=ended, word=Hold.SETUP)) if ended else WAITING
    apply = asked.apply
    run = asked.run(apply)
    # Each machine's deployment on GitHub, as GitHub says it stands.
    parts = deployed(apply)
    stands = standing_of(run)
    if stands.live:
        return Read(stands, parts)
    stated, hosts = run.evidence.stated, set(run.evidence.hosts)
    # A pull that failed for an app beside this update's released this one all the same.
    beside = released_beside(stated, _scope(state).apps)
    applied = hosts <= pulls_applied(stated) | beside
    if stands.state != DONE and not (applied and beside):
        return Read(replace(stands, word="Failed"), parts, yours=True)
    # Applied only where every machine's pull released every app and its unit ended well.
    if not applied:
        return Read(replace(stands, state=FAILED, word="Incomplete"), parts, yours=True)
    # Applied only once each container read since runs what the update moves it to.
    if behind := [item for item in _read_since(_scope(state).items, apply) if state.behind(item)]:
        said = str(dotted(*(f"{item.running.name} runs {item.standing.tag}" for item in behind)))
        return Read(
            Standing(FAILED, said, word="Incomplete", url=stands.url, run=stands.run, ended=stands.ended),
            parts,
            yours=True,
        )
    return Read(Standing(DONE, word="Done", url=stands.url, run=stands.run, ended=stands.ended), parts)


def _stands_on(state: UpdateState) -> Iterator[Freshness]:
    """How old the reading of each container it moves is, and, until its
    apply is asked, that of the repository its pull request is in."""

    for item in _scope(state).items:
        yield freshness(CONTAINER_KIND, item.running.observed_at)
    repository = repository_for(state.managed.repository) if state.managed else None
    if repository is not None and _asked(state).apply is None:
        yield repository.reading


@dataclass(frozen=True, slots=True)
class _Scope:
    """What an update moves: each app by its pull request where that is
    read, each app by name, and the containers that run them."""

    pulls: tuple[AppUpdate, ...]
    apps: tuple[str, ...]
    items: tuple[Container, ...]


def _scope(state: UpdateState) -> _Scope:
    """What ``state``'s update moves, the one read of it: every app its pull
    request moves while that is read, else those its instance carries, else
    the one its container is of."""

    if (update := state.update) is not None:
        pulls = of_pull(update.pull_request)
        apps = tuple(dict.fromkeys(each.app for each in pulls))
        return _Scope(pulls, apps, tuple(item for each in pulls for item in each.containers))
    if (managed := state.managed) is None:
        return _Scope((), (), ())
    found = [move.what for move in carried(state.row).moves] if state.row is not None else [managed.app]
    apps = tuple(dict.fromkeys(found))
    return _Scope((), apps, tuple(item for app in apps for item in of_app(managed.repository, app)))


def _read_since(items: tuple[Container, ...], apply: OperationRequest) -> list[Container]:
    """Those of ``items`` HQ read after ``apply`` ended, none before it ends."""

    ended = apply.completed_at
    return [item for item in items if ended and item.running.observed_at and item.running.observed_at >= ended]


def _health(state: UpdateState) -> Read | None:
    """What each container it moves says of itself once its apply ended,
    however it ended, as HQ last read it: its own health check while it
    runs, else the state it stopped in; waiting until a read after it ended,
    and while none runs the release the update moves it to, whose health
    this is."""

    asked = _asked(state)
    if (apply := asked.apply) is None:
        # Its merge is applied by a press, offered once a read holds the merge.
        unread = asked.merge if state.update is not None and refusal(asked.merge) is not None else None
        return Read(Standing(QUEUED, since=unread.completed_at, word="Checking…")) if unread else WAITING
    if apply.state in UNENDED:
        return WAITING
    items = _scope(state).items
    if not items and _listed_since(apply):
        return Read(Standing(FAILED, word="Container not found"))
    read = _read_since(items, apply)
    if not read or len(read) < len(items):
        # Waiting its turn on HQ's next read: work under way, which its row follows, never yet the person's.
        return Read(Standing(QUEUED, since=apply.completed_at, word="Checking…"))
    released = [item for item in read if not state.behind(item)]
    if not released:
        return WAITING
    read_at = max(at for item in read if (at := item.running.observed_at))
    seen = [(item, item.running.seen) for item in released]
    said = [
        (item, word) for item, each in seen if (word := each.check if each.state.running else each.state) is not None
    ]
    if not said:
        return Read(replace(NO_CHECK, ended=read_at))
    parts = tuple(
        Step(
            item.running.name,
            Standing(_judged(word), word=capfirst(word.value), ended=item.running.observed_at),
            by=HOST,
        )
        for item, word in said
    )
    for state_of in (FAILED, RUNNING):
        if (worst := next((part for part in parts if part.standing.state == state_of), None)) is not None:
            return Read(Standing(state_of, since=apply.completed_at, word=worst.standing.word, ended=read_at), parts)
    return Read(Standing(DONE, "Healthy", ended=read_at), parts)


# How the step stands where no container the update moves declares a health check.
NO_CHECK = Standing(DONE, "No health check")


def _judged(word: HealthCheck | ContainerState) -> str:
    """How a container's step stands by what it says of itself: under way while its check still starts."""

    if word == HealthCheck.STARTING:
        return RUNNING
    return DONE if word.tone == Tone.GOOD else FAILED


def _listed_since(apply: OperationRequest) -> bool:
    """Whether every machine's containers were read after ``apply`` ended."""

    ended = apply.completed_at
    return ended is None or all(
        each.observed_at is not None and each.observed_at >= ended for each in snapshots_of(CONTAINER_KIND)
    )


def again(state: UpdateState) -> OperationAsked | None:
    """What a second press answers while HQ moves the update, or once it
    moved it: where it stands, queuing nothing; None while a press would act."""

    asked = _asked(state)
    lines, operation = state.lines, asked.apply or asked.merge
    if lines is None or not state.flow.at_work or operation is None:
        return None
    step = lines.step
    said = str(dotted(step.said, step.detail))
    message = ended(f"Already requested. {said}" if step.live else said)
    return operation_asked(operation, queued=False, standing=step.standing, message=message, run=asked.run(operation))


@projected
def _of_containers() -> dict[str, UpdateState]:
    """Each update some container waits on that HQ moves through its steps,
    by the subject its way is keyed by (``UpdateState.way``): one for every container it moves."""

    subjects: dict[str, UpdateState] = {}
    for item in containers():
        if (state := update_state(item)) is not None and state.workflow:
            subjects.setdefault(state.way, state)
    return subjects


def _waited_on(filed: Filed | None) -> dict[str, UpdateState]:
    """Each update a container waits on, or the one ``filed`` is: the first
    container its instance, or its key before any work is filed, places in it."""

    if filed is None:
        return _of_containers()
    for item in containers():
        stands = placed(item, (filed.row,) if filed.row is not None else ())
        if stands is None or stands.way != filed.key:
            continue
        if filed.row is None and (moving := stands.update or stands.managed) is not None:
            # Work under another key may move it already.
            stands = placed(item, rows_naming(moving)) or stands
        if stands.way == filed.key and (state := state_as(item, stands)).workflow:
            return {state.way: state}
    return {}


def _update(filed: Filed) -> UpdateState | None:
    """The update ``filed`` is, as a container waiting on it says, else by what
    its instance carries once none does: its apply ran, or its reading is late."""

    state: UpdateState | None = filed.record
    if state is not None or filed.row is None:
        return state
    held = carried(filed.row)
    app = held.moves[0].what if held.moves else ""
    managed = Managed(held.names.get("repository", ""), app, "", "")
    return UpdateState(UpdateKind.MERGED, managed=managed, way=filed.key, row=filed.row)


def moves_of(state: UpdateState) -> tuple[Move, ...]:
    """Everything the change moves, from what to what: every pin of its pull
    request, or of its app where the default branch moved it."""

    if (update := state.update) is not None:
        head = (made_in(state.row) if state.row is not None else "") or update.head
        return tuple(
            move_of(
                each.containers[0] if each.containers else None,
                each.app,
                target,
                head,
                _released(each),
                settings=each.settings,
            )
            for each in _scope(state).pulls
            for target in each.targets or ("",)
        )
    if state.row is not None:
        return moves_in(state.row)
    if (managed := state.managed) is None or state.kind != UpdateKind.MERGED:
        return (state.move,)
    pins = {merged_as(item)[0]: item for item in _scope(state).items}
    head = head_of(managed.repository)
    return tuple(
        move_of(item, managed.app, pin, head, settings=not pin and state.settings) for pin, item in pins.items()
    )


def _released(update: AppUpdate) -> str:
    """The page of the release ``update`` moves its app to, "" where none is read."""

    plans = filter(None, map(plan_for, update.containers))
    return next((plan.release.url for plan in plans if plan.release), "")


def _weighed(state: UpdateState) -> tuple[Weighed, ...]:
    """What its reader weighs before they approve it, each once: how old it is, what it
    fixes and brings, the data it may rewrite and what checks it afterwards."""

    scope = _scope(state)
    plans: dict[str, Plan] = {}
    for item in scope.items:
        plan, managed = None if state.settings else plan_for(item), managed_by(item)
        if plan is not None and managed is not None:
            plans.setdefault(managed.app, plan)
    fixes = {each.app: each.fixes_said for each in scope.pulls} or {app: plan.fixes_said for app, plan in plans.items()}
    released = {app: plan.release.published_at for app, plan in plans.items() if plan.release}
    found = (
        ("Released", {app: Answer(when_day(at)) for app, at in released.items() if at}),
        ("Fixes", fixes if any(item.standing.known_vulnerabilities for item in scope.items) else {}),
        (BRINGS, {each.app: each.brings_said for each in scope.pulls}),
        ("Upgrade", {app: Answer(plan.change_label, (plan.risk_said,)) for app, plan in plans.items()}),
        ("Data", {app: plan.data_said for app, plan in plans.items()}),
        ("Health check", {app: plan.verified_said for app, plan in plans.items()}),
    )
    # A pull request that moves no version is said by the files it edits.
    edits = {path for each in scope.pulls if each.settings for path in each.files or ()}
    known = ((label, _together(answers)) for label, answers in found if answers)
    changes = [path for each in scope.pulls for path in each.files or ()]
    weighed = (*known, *reached(scope.items, releasing(scope.items, changes), edits=edits))
    return tuple(Weighed.of(label, answer) for label, answer in weighed)


def _together(answers: Mapping[str, Answer]) -> Answer:
    """What the apps' ``answers`` come to: the most severe, each app's own listed where there are several."""

    worst = min(answers.values(), key=lambda answer: Tone(answer.tone).rank if answer.tone else len(Tone))
    if len(answers) == 1:
        return worst
    return replace(worst, each=tuple(f"{app}: {lower_first(answer.short)}" for app, answer in answers.items()))


def _about(state: UpdateState) -> str:
    return f"Update {get_text_list(list(_scope(state).apps), 'and')}"


def _carries(state: UpdateState) -> Carried | None:
    """What the update carries as it is approved, or applied by hand; what
    its instance carries already once its pull request is read no more, but
    for what its pull reaches, which other merges and applies move."""

    update, scope = state.update, _scope(state)
    if update is None and state.row is not None:
        held = carried(state.row)
        kept = [each for each in held.weighed if each.label not in REACHES]
        now = [each for each in _weighed(state) if each.label in REACHES] if state.row.ended_at is None else ()
        return held.model_copy(update={"moves": moves_of(state), "weighed": (*kept, *now)})
    if update is None:
        assert state.managed is not None  # noqa: S101 - an update with no pull request moved is in a repository HQ manages
        commit = next((made for _pin, made in map(merged_as, scope.items) if made), "")
        names = {"repository": state.managed.repository, "commit": commit}
        return Carried(names=names, moves=moves_of(state), on=acted_on(scope.items), weighed=_weighed(state))
    return Carried(
        names={
            "repository": update.repository,
            "pull_request": update.pull_request,
            "branch": update.branch,
        },
        moves=moves_of(state),
        weighed=_weighed(state),
        on=acted_on(scope.items),
        # The steps an approval is given on, each as it stands.
        steps=tuple(Said.of(step) for spec in (PULL_REQUEST, CHECKS) if (step := spec.of(state)) is not None),
    )


def _again(failed: WorkflowInstance, later: WorkflowInstance) -> bool:
    """Whether ``later`` moved each app ``failed`` was to, in its repository."""

    was, since = carried(failed), carried(later)
    apps = {move.what for move in was.moves}
    same = was.names.get("repository") == since.names.get("repository")
    return same and bool(apps) and apps <= {move.what for move in since.moves}


def _revert(row: WorkflowInstance) -> ActionLink | None:
    """Where GitHub takes back what it merged; None for one it merged nothing of."""

    merged = any(each.title == MERGE.title and each.state == DONE for each in steps_said(row))
    url = pull_request(row) if merged else ""
    return read_link("revert", "Revert on GitHub", url) if url else None


def acted_on(items: Iterable[Container]) -> tuple[Place, ...]:
    """Each container of ``items``, and the machine it runs on, by its page."""

    found = [Place(name=item.running.name, url=item.url) for item in items]
    return tuple(dict.fromkeys((*found, *(Place(name=item.machine.name, url=item.machine.url) for item in items))))


# The example estate's updates, by the subject each seed leaves its way at
# (``UpdateState.way``): an open pull request, an app merged and not applied,
# and Renovate's branch it holds.
_UPDATED, _MERGED = "example/homelab#58", "example/homelab:immich"
_HELD, _SOURCE, _FIX = (
    "example/homelab@renovate/jellyfin",
    "example/homelab#61",
    "example/homelab@hq/harden/thumbnailer-thumbnailer-not-privileged",
)

PULL_REQUEST = StepSpec(
    "Pull request",
    _pull_request,
    GITHUB,
    takes=OPEN_PRESS,
    applies=_MOVED,
    then=Then(OperationRequest.Action.PROPOSE, proposed),
)
CHECKS = StepSpec("Checks", _checks, GITHUB, applies=_opening, asked=PULL_REQUEST)
APPROVE = StepSpec("Change approval", _approve, PERSON, takes=APPROVE_PRESS, applies=_opening)
MERGE = StepSpec(
    "Merge",
    _merge,
    GITHUB,
    applies=_opening,
    asked=APPROVE_PRESS,
    then=Then(OperationRequest.Action.MERGE, apply_merged),
)
APPLY = StepSpec(
    "Apply", _apply, HOST, takes=APPLY_PRESS, applies=_MOVED, then=Then(OperationRequest.Action.RUN, after_apply)
)
HEALTH = StepSpec("Health check", _health, HOST, applies=_MOVED, asked=APPLY)


UPDATE = SequenceSpec(
    "app_update",
    (PULL_REQUEST, CHECKS, APPROVE, MERGE, APPLY, HEALTH),
    about=_about,
    subject=_update,
    stands_on=_stands_on,
    records=_waited_on,
    press=lambda state: Press(state.action.capability, state.action.target) if state.action else None,
    filed_as=lambda state: state.action.instance if state.action else "",
    carries=_carries,
    # An approval asked for waits only while the update still offers that press.
    needs=lambda state, capability: state.action is not None and state.action.capability == capability,
    again=_again,
    once_ended=_revert,
    examples={
        "held": Example("app-updates", _HELD, PULL_REQUEST, IDLE, PULL_REQUEST, row="do"),
        "asked": Example("app-update-asked", _HELD, PULL_REQUEST, RUNNING, row="wait"),
        "opening": Example("app-update-running", _HELD, PULL_REQUEST, RUNNING, row="wait"),
        "opened": Example("app-update-opened", _HELD, PULL_REQUEST, RUNNING, row="wait"),
        "not-opened": Example("app-update-failed", _HELD, PULL_REQUEST, FAILED, PULL_REQUEST, row="do"),
        "checks-running": Example("app-update-checks-running", _UPDATED, CHECKS, RUNNING, APPROVE, row="wait"),
        "checks-failed": Example("app-update-checks-failed", _UPDATED, CHECKS, FAILED, APPROVE, row="do"),
        # Its image scan refused the new image: nothing is anyone's until its publisher builds a fixed one.
        "scan-refused": Example("app-update-scan-refused", _UPDATED, CHECKS, FAILED, APPROVE),
        # Its branch conflicts with its base, so GitHub would refuse the merge its approval asks.
        "conflicted": Example("app-update-conflicted", _UPDATED, APPROVE, IDLE, APPROVE, row="do"),
        "to-approve": Example("app-updates", _UPDATED, APPROVE, IDLE, APPROVE, row="approve"),
        # Open while its machine waits for a setup, which its release would come before: nothing is asked of it yet.
        "ahead-of-setup": Example("app-update-ahead-of-setup", "example/playbooks#58", APPROVE, IDLE, APPROVE),
        # One that changes that setup itself is approved, and says what its release follows.
        "changes-setup": Example(
            "app-update-changes-setup",
            "example/playbooks#58",
            APPROVE,
            IDLE,
            APPROVE,
            row="approve",
            says="Released after: Apply host.yml at a commit",
        ),
        # Merged with that setup, on the machine it runs on and on another it sets up: the setup's row is the one for both.
        "after-setup": Example("app-update-ahead-of-setup", "example/playbooks:forgejo", APPLY, IDLE, APPLY),
        "after-setup-elsewhere": Example(
            "app-update-ahead-of-setup", "example/playbooks:uptime-kuma", APPLY, IDLE, APPLY
        ),
        # Merged since that setup, whose release is not of it.
        "after-setup-since": Example("app-update-ahead-of-setup", "example/playbooks:jellyfin", APPLY, IDLE, APPLY),
        # That setup's apply failed, so its apps still wait for it; turned down, they wait no more and say so.
        "setup-failed": Example("app-update-setup-failed", "example/playbooks:forgejo", APPLY, IDLE, APPLY),
        "setup-rejected": Example(
            "app-update-setup-rejected",
            "example/playbooks:uptime-kuma",
            APPLY,
            IDLE,
            APPLY,
            row="do",
            says="1 setup not applied",
        ),
        # A change to the sources its host builds its image from is approved as a pin's is.
        "source-to-approve": Example("app-update-source", _SOURCE, APPROVE, IDLE, APPROVE, row="approve"),
        # A fix's press is its approval: it waits on its checks, and one failing ends it, pressed again.
        "fix-checking": Example("fix-checking", _FIX, CHECKS, RUNNING, row="wait"),
        "fix-checks-failed": Example("fix-checks-failed", _FIX, CHECKS, FAILED, APPROVE, row="do"),
        "merging": Example("update-merging", _UPDATED, MERGE, QUEUED, row="wait"),
        # Its machine refused the login the apply plays as, so it is refused before it is asked.
        "login-refused": Example("update-login-refused", _UPDATED, APPROVE, FAILED, APPROVE, row="do"),
        "applying": Example("update-applying", _UPDATED, APPLY, RUNNING, row="wait"),
        # One pull request moves two apps: one way, whose one apply moves both.
        "applying-paired": Example("update-applying-paired", _UPDATED, APPLY, RUNNING, row="wait"),
        # An older pull request of the same app, from the pin the merge moved off, moves nothing.
        "applying-beside-stale": Example("update-applying-beside-stale", _UPDATED, APPLY, RUNNING, row="wait"),
        "not-applied": Example("update-not-applied", _UPDATED, APPLY, FAILED, APPLY, row="do"),
        # A commit merged since that leaves the app alone keeps its failed apply on its card.
        "not-applied-merged-since": Example(
            "update-not-applied-merged-since", _UPDATED, APPLY, FAILED, APPLY, row="do"
        ),
        # Its run ended well, yet the container HQ read since runs the release before: apply it again.
        "applied-behind": Example("update-applied-behind", _UPDATED, APPLY, FAILED, APPLY, row="do"),
        # Each app released, and the pull's unit failed at a step after them: no container waits on an apply again.
        "unit-failed": Example("update-unit-failed", _UPDATED, APPLY, FAILED, row="do"),
        # Released, and an app beside it in the same pull failed: the run failed, and this update did not.
        "partly-released": Example("update-built-partly-released", _SOURCE, row="done"),
        # Approved, merged, and its apply waiting behind the run on its machine.
        "apply-queued": Example("update-apply-queued", _UPDATED, APPLY, QUEUED, row="wait"),
        # Applied, its Health check waits on HQ's next read of its containers.
        "health-unread": Example("update-applied-unread", _UPDATED, HEALTH, QUEUED, row="wait"),
        # Its container runs the release it moved to, so its row says the apply for a while.
        "applied": Example("update-applied", _UPDATED, row="done"),
        # GitHub squashed it into a commit no pin and no pull request's head names: the same instance, every step kept.
        "applying-built": Example("update-built-applying", _SOURCE, APPLY, RUNNING, row="wait"),
        "applied-built": Example("update-built-applied", _SOURCE, row="done"),
        "merged": Example("app-updates", _MERGED, APPLY, IDLE, APPLY, row="do"),
        # Its default branch changed a setting its release reads, and no image.
        "settings": Example("app-update-settings", "example/playbooks:jellyfin", APPLY, IDLE, APPLY, row="approve"),
        # No playbook that applies updates is adopted, so its apply is held back saying so.
        "merged-unadopted": Example("standard", _MERGED, APPLY, IDLE, APPLY, row="do"),
        # Another playbook releases it on its machine, so its apply is held back saying so.
        "released-elsewhere": Example("app-update-released-elsewhere", _MERGED, APPLY, IDLE, APPLY, row="do"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the containers domain declares."""

    return (UPDATE,)
