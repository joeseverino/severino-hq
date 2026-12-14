"""An app update's way from a newer release to running it, declared as a
sequence (``sequences.SequenceSpec``): the pull request Renovate opens, its
checks on GitHub, the approval that is the person's press, the preview on the
host, the merge on GitHub, the apply on the host and the health check after
it. Each step is read from the one record that holds it: the repository's
reading for the first two, and for the rest the operation each press queued,
filed under the update's identity."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .app_update_approval import APPLY as APPLY_PRESS, APPROVE as APPROVE_PRESS, apply_merged, run_ended
from .app_update_deployments import deployed, run_started
from .app_update_open import OPEN as OPEN_PRESS, fix_of, proposed
from .app_updates import UpdateKind, UpdateState, of_app, update_state
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .containers.running import Container, containers
from .github_estate import check_state, check_step
from .labels import capfirst, dotted
from .moments import when
from .projection import read_once
from .quoted import Quoted
from .routes import reverse
from .sequences import PERSON, Example, Read, SequenceSpec, Step, StepSpec
from .tone import Tone
from .ui import agreed, ended
lazy from .app_update_approval import RECEIPT, REFUSED, pull_applied, waits_on
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_runs import CHECK
lazy from .resource_operations import OperationAsked, operation_asked, refusal
lazy from .work_runs import run_rows, standing_of

if TYPE_CHECKING:
    from .work_runs import WorkRun

# A step waiting on the steps before it, said in the words its declaration gives.
WAITING = Read(Standing(IDLE))


def _login_refused(state: UpdateState) -> Read:
    """The person's step while a machine the run logs in to refuses its login, in its finding's words."""

    return Read(Standing(FAILED, state.approval.held, word="Login refused"), yours=True)


# The kinds of update HQ moves through its steps; the rest a person moves by
# hand. One merged already has its pull request's steps behind it.
_MOVED = frozenset({UpdateKind.OPEN, UpdateKind.MERGED, UpdateKind.HELD})
_OPENING = _MOVED - {UpdateKind.MERGED}


def _moved(state: UpdateState) -> bool:
    return state.kind in _MOVED


def _opening(state: UpdateState) -> bool:
    return state.kind in _OPENING


@dataclass(frozen=True, slots=True)
class _Asked:
    """The operations of an update (``update_id``): while its pull request is
    open, the newest preview at its head and the merge and apply since; once
    merged, the newest apply, kept however it ended until a newer one. Each
    is read once as the row every list of work draws (``run``)."""

    preview: OperationRequest | None = None
    merge: OperationRequest | None = None
    apply: OperationRequest | None = None
    rows: Mapping[str, WorkRun] = field(default_factory=dict)

    def run(self, operation: OperationRequest) -> WorkRun:
        return self.rows[str(operation.pk)]


def _asked(state: UpdateState) -> _Asked:
    # Only an update HQ moves has an identity its operations are filed under.
    if not state.identity:
        return _Asked()
    head = state.update.head if state.update else ""
    return read_once(f"app_update_flow.{state.identity}@{head}", lambda: _of(state.identity, head))


def _of(identity: str, head: str) -> _Asked:
    asked = UPDATE.filed().get(identity, ())
    applies = (each for each in asked if each.action == "run" and CHECK not in (each.input or {}))
    if not head:
        return _read(apply=next(applies, None))
    preview = next(
        (
            each
            for each in asked
            if each.action == "run"
            and (each.input or {}).get(CHECK)
            and ((each.input or {}).get("parameters") or {}).get(REVISION) == head
        ),
        None,
    )
    if preview is None:
        return _Asked()
    merge = next((each for each in asked if each.action == "merge" and each.created_at >= preview.created_at), None)
    apply = next((each for each in applies if each.created_at >= preview.created_at), None)
    return _read(preview, merge, apply if merge is not None else None)


def _read(
    preview: OperationRequest | None = None,
    merge: OperationRequest | None = None,
    apply: OperationRequest | None = None,
) -> _Asked:
    found = [each.pk for each in (preview, merge, apply) if each is not None]
    operations = OperationRequest.objects.filter(pk__in=found).select_related("resource")
    rows = run_rows(operations) if found else []
    return _Asked(preview, merge, apply, {row.id: row for row in rows})


def _ran(run: WorkRun, *, ended: str = "") -> Standing:
    """A step that is a run, as every list of work says it, said ``ended``
    with where it stopped once it ended badly."""

    standing = standing_of(run)
    if standing.state != FAILED and not ended:
        return standing
    task, said = run.stopped
    evidence = run.evidence
    # A run that stated readings says what went wrong in their words, which
    # its failed task's own message (a receipt, however its playbook printed it) only repeats.
    if task and evidence.stated:
        said = ""
    # A note worded from its readings says their records to act on already.
    # A task's warning says where a run that failed went wrong; one that ended well stands beside its task.
    amiss = (
        ()
        if said and said == evidence.told
        else (*evidence.amiss, *(evidence.warned if standing.state == FAILED else ()))
    )
    lines = (said, *(line for line, _tone in amiss))
    # What the playbook said in its own words stays apart from HQ's.
    stated = Quoted(str(dotted(*(line for line in lines if isinstance(line, Quoted)))))
    words = (f"At “{task}”" if task else "", *(line for line in lines if not isinstance(line, Quoted)))
    return Standing(
        FAILED, str(dotted(*words)), since=standing.since, word=ended or standing.label, url=standing.url, stated=stated
    )


def _ended_badly(asked: _Asked) -> bool:
    """Whether the newest approval stopped before its merge landed, so the person may approve again."""

    last = asked.merge or asked.preview
    stands = standing_of(asked.run(last)).state if last is not None else IDLE
    return stands == FAILED or (asked.merge is None and stands == DONE)


def _pull_request(state: UpdateState) -> Read:
    if state.kind == UpdateKind.MERGED:
        assert state.managed is not None  # noqa: S101 - a merged update is in a repository HQ manages
        return Read(Standing(DONE, note=f"In {state.managed.repository}", word="Merged"))
    if (update := state.update) is not None:
        return Read(Standing(DONE, update.label, word="Opened", url=update.url))
    return Read(state.pull or Standing(IDLE), yours=True)


def _checks(state: UpdateState) -> Read:
    if (update := state.update) is None:
        return WAITING
    said = update.checks.state if update.checks else ""
    word, at = check_state(said) if said else ("None reported", IDLE)
    parts = tuple(map(check_step, update.check_runs))
    if update.checks is not None and (checks := update.checks_said).why:
        # A failure names what failed and why, and leads to the page that shows
        # it, unless a part already does: the failing check's run among them.
        named = f"{agreed(len(update.checks.failing), 'Failing check', 'Failing checks')}: {checks.failing}"
        note = f"{ended(named)} {checks.why}" if checks.failing else checks.why
        linked = any(part.standing.url == checks.run for part in parts)
        return Read(Standing(at, note=note, word=word, url="" if linked else checks.run), parts)
    passed = f"{sum(part.done for part in parts)} of {len(parts)} passed" if parts else ""
    return Read(Standing(at, note=passed, word=word), parts)


def _approve(state: UpdateState) -> Read:
    asked = _asked(state)
    if (asked.preview or asked.merge) is not None and not _ended_badly(asked):
        return Read(Standing(DONE, word="Approved"))
    if asked.preview is None and (fixed := _fixed(state)) is not None:
        return fixed
    if state.approval.adopt:
        return Read(
            Standing(IDLE, state.approval.held, word="Needs a playbook", url=reverse("control_plane:playbooks")),
            yours=True,
        )
    if state.approval.login:
        return _login_refused(state)
    if state.kind != UpdateKind.OPEN:
        return Read(Standing(IDLE), yours=True)
    return _held(state)


def _fixed(state: UpdateState) -> Read | None:
    """The person's step of a fix HQ proposed, which its press of Fix took
    (``app_update_open``): approved while its head is the commit HQ made and
    nothing refused its preview; else stopped, saying why, and theirs to
    approve as it stands. None for any other update."""

    update = state.update
    if update is None or not update.proposed or (fix := fix_of(update.repository, update.branch)) is None:
        return None
    if update.head != fix.head:
        return Read(Standing(FAILED, MOVED, word="Stopped"), yours=True)
    if fix.refused is not None:
        return Read(fix.refused, yours=True)
    return Read(Standing(DONE, word="Approved"))


# Why a fix's press merges nothing more, once its branch moved.
MOVED = "Its branch has a commit HQ did not make"


def _held(state: UpdateState) -> Read:
    """The person's step: what its press does, and while something holds
    the press, what clears it in a few words, linked to the run in its way;
    nothing while its pull request's checks have not passed, which its
    Checks step says."""

    approval, update = state.approval, state.update
    checking = update is not None and (update.checks.state if update.checks else "") != "success"
    word = "" if not approval.held or checking else approval.clears
    url = approval.run.url if approval.held and approval.run else ""
    return Read(Standing(IDLE, approval.said, word=word, url=url), yours=True)


def _preview(state: UpdateState) -> Read:
    asked = _asked(state)
    if (preview := asked.preview) is None:
        return WAITING
    run = asked.run(preview)
    standing = standing_of(run)
    if standing.state == DONE:
        return Read(Standing(DONE, _receipts(run), word="Passed", url=run.url))
    return Read(_ran(run, ended="" if standing.live else "Failed"))


def _receipts(run: WorkRun) -> str:
    """What each machine's last pull proved, as ``run`` stated it: how much its apply releases there."""

    return str(
        dotted(
            *(
                f"{reading.host}: {said}"
                for reading in run.evidence.readings
                if reading.kind == RECEIPT
                for _title, said, _tone in reading.records
            )
        )
    )


def _merge(state: UpdateState) -> Read:
    asked = _asked(state)
    if asked.merge is None:
        refused = refusal(asked.preview)
        return Read(refused) if refused is not None else WAITING
    merge = asked.merge
    stands = standing_of(asked.run(merge))
    if stands.live:
        standing = _ran(asked.run(merge))
        return Read(
            Standing(standing.state, str(dotted(standing.note, waits_on(merge))), standing.since, word=standing.label)
        )
    if stands.state == DONE:
        return Read(Standing(DONE, word="Done", url=state.update.url if state.update else ""))
    result = merge.result or {}
    word, why = REFUSED.get(str((result.get("status") or {}).get("refused") or "")) or (
        "Failed",
        str(result.get("message") or ""),
    )
    return Read(Standing(FAILED, note=why or "GitHub gave no reason", word=word))


def _apply(state: UpdateState) -> Read:
    asked = _asked(state)
    if asked.apply is None:
        if (refused := refusal(asked.merge)) is not None:
            return Read(refused)
        if state.kind == UpdateKind.MERGED and state.approval.login:
            return _login_refused(state)
        if state.kind == UpdateKind.MERGED:
            return _held(state)
        return WAITING
    apply = asked.apply
    run = asked.run(apply)
    # Each machine's deployment on GitHub, as GitHub says it stands.
    parts = deployed(apply)
    stands = standing_of(run)
    if stands.live:
        return Read(_ran(run), parts)
    if stands.state != DONE:
        return Read(_ran(run, ended="Failed"), parts, yours=True)
    # Applied only where every machine's pull released every app.
    if not pull_applied(run.evidence.stated):
        return Read(_ran(run, ended="Incomplete"), parts, yours=True)
    # Applied only once each container read since runs what the update moves it to.
    if behind := [item for item in _read_since(_items(state), apply) if state.behind(item)]:
        said = str(dotted(*(f"{item.running.name} runs {item.standing.tag}" for item in behind)))
        return Read(Standing(FAILED, said, word="Incomplete", url=run.url), parts, yours=True)
    return Read(Standing(DONE, word="Done", url=run.url), parts)


def _items(state: UpdateState) -> tuple[Container, ...]:
    """The containers ``state``'s update moves."""

    if state.update:
        return state.update.containers
    assert state.managed is not None  # noqa: S101 - an update with no pull request moved is in a repository HQ manages
    return of_app(state.managed.repository, state.managed.app)


def _read_since(items: tuple[Container, ...], apply: OperationRequest) -> list[Container]:
    """Those of ``items`` HQ read after ``apply`` ended, none before it ends."""

    ended = apply.completed_at
    return [item for item in items if ended and item.running.observed_at and item.running.observed_at > ended]


def _health(state: UpdateState) -> Read:
    """What each container it moves says of itself once its apply ended,
    however it ended, as HQ last read it: its own health check while it
    runs, else the state it stopped in; waiting until a read after it ended,
    and while none runs the release the update moves it to, whose health
    this is."""

    apply = _asked(state).apply
    if apply is None or apply.state in UNENDED:
        return WAITING
    items = _items(state)
    read = _read_since(items, apply)
    if not read or len(read) < len(items):
        return Read(Standing(IDLE, word="Once HQ reads it after the apply"))
    released = [item for item in read if not state.behind(item)]
    if not released:
        return WAITING
    said = [(item, item.running.check if item.running.state.running else item.running.state) for item in released]
    said = [(item, word) for item, word in said if word is not None]
    if not said:
        return Read(Standing(DONE, word="None declared"))
    parts = tuple(
        Step(
            item.running.name,
            Standing(DONE if word.tone == Tone.GOOD else FAILED, when(item.running.observed_at), word=word.value),
            by=HOST,
        )
        for item, word in said
    )
    worst = next((word for _item, word in said if word.tone != Tone.GOOD), None)
    if worst is not None:
        return Read(Standing(FAILED, word=capfirst(worst.value)), parts)
    return Read(Standing(DONE, word="Healthy"), parts)


def again(state: UpdateState) -> OperationAsked | None:
    """What a second press answers while HQ moves the update, or once it
    moved it: where it stands, queuing nothing; None while a press would act."""

    asked = _asked(state)
    lines, operation = state.lines, asked.apply or asked.merge or asked.preview
    if lines is None or not state.flow.at_work or operation is None:
        return None
    step = lines.step
    said = str(dotted(step.said, step.detail))
    message = ended(f"Already asked. {said}" if step.live else said)
    return operation_asked(operation, queued=False, standing=step.standing, message=message, run=asked.run(operation))


def _subjects() -> dict[str, UpdateState]:
    """Each container whose update HQ moves through its steps, by its address, ``machine:container``."""

    states = ((item.address, update_state(item)) for item in containers())
    return {address: state for address, state in states if state is not None and _moved(state)}


# The example estate's containers, by the step each seed leaves its update at.
_UPDATED, _MERGED, _HELD = "docker-host-01:home-automation", "docker-host-01:immich", "docker-host-01:jellyfin"
_BUILT = "docker-host-01:thumbnailer"

PULL_REQUEST = StepSpec("Pull request", _pull_request, GITHUB, takes=OPEN_PRESS, applies=_moved)
CHECKS = StepSpec("Checks", _checks, GITHUB, applies=_opening)
APPROVE = StepSpec("Approve", _approve, PERSON, takes=APPROVE_PRESS, applies=_opening)
PREVIEW = StepSpec("Preview", _preview, HOST, applies=_opening)
MERGE = StepSpec("Merge", _merge, GITHUB, applies=_opening)
APPLY = StepSpec("Apply", _apply, HOST, takes=APPLY_PRESS, applies=_moved)
HEALTH = StepSpec("Health check", _health, HOST, applies=_moved)

UPDATE = SequenceSpec(
    "app_update",
    (PULL_REQUEST, CHECKS, APPROVE, PREVIEW, MERGE, APPLY, HEALTH),
    about=lambda state: f"Update {state.move}" if state.move else "Update",
    subjects=_subjects,
    press=lambda state: state.action.capability if state.action else "",
    follow_ons={
        OperationRequest.Action.RUN: run_ended,
        OperationRequest.Action.MERGE: apply_merged,
        OperationRequest.Action.PROPOSE: proposed,
    },
    starts={OperationRequest.Action.RUN: run_started},
    filed_as=lambda state: state.identity,
    examples={
        "held": Example("app-updates", _HELD, PULL_REQUEST, IDLE, PULL_REQUEST),
        "asked": Example("app-update-asked", _HELD, PULL_REQUEST, RUNNING),
        "opening": Example("app-update-running", _HELD, PULL_REQUEST, RUNNING),
        "opened": Example("app-update-opened", _HELD, PULL_REQUEST, RUNNING),
        "not-opened": Example("app-update-failed", _HELD, PULL_REQUEST, FAILED, PULL_REQUEST),
        "checks-running": Example("app-update-checks-running", _UPDATED, CHECKS, RUNNING, APPROVE),
        "checks-failed": Example("app-update-checks-failed", _UPDATED, CHECKS, FAILED, APPROVE),
        "to-approve": Example("app-updates", _UPDATED, APPROVE, IDLE, APPROVE),
        # Another run working on its machine holds the press until it ends.
        "approve-held": Example("update-approve-held", _UPDATED, APPROVE, IDLE, APPROVE),
        # A change to the sources its host builds its image from is approved as a pin's is.
        "source-to-approve": Example("app-update-source", _BUILT, APPROVE, IDLE, APPROVE),
        # A fix's press is its approval: it waits on its checks, and one failing ends it, pressed again.
        "fix-checking": Example("fix-checking", _BUILT, CHECKS, RUNNING),
        "fix-checks-failed": Example("fix-checks-failed", _BUILT, CHECKS, FAILED, APPROVE),
        "previewing": Example("update-queued", _UPDATED, PREVIEW, QUEUED),
        "preview-failed": Example("update-preview-failed", _UPDATED, PREVIEW, FAILED, APPROVE),
        # Its machine refused the login the preview plays as, so it is refused before it is asked.
        "login-refused": Example("update-login-refused", _UPDATED, APPROVE, FAILED, APPROVE),
        "applying": Example("update-applying", _UPDATED, APPLY, RUNNING),
        # One pull request moves two apps, so the one apply is a step of each.
        "applying-paired": Example("update-applying-paired", _HELD, APPLY, RUNNING),
        # An older pull request of the same app, from the pin the merge moved off, moves nothing.
        "applying-beside-stale": Example("update-applying-beside-stale", _UPDATED, APPLY, RUNNING),
        "not-applied": Example("update-not-applied", _UPDATED, APPLY, FAILED, APPLY),
        # A commit merged since that leaves the app alone keeps its failed apply on its card.
        "not-applied-merged-since": Example("update-not-applied-merged-since", _UPDATED, APPLY, FAILED, APPLY),
        # Its run ended well, yet the container HQ read since runs the release before: apply it again.
        "applied-behind": Example("update-applied-behind", _UPDATED, APPLY, FAILED, APPLY),
        "merged": Example("app-updates", _MERGED, APPLY, IDLE, APPLY),
        # Another playbook releases it on its machine, so its apply is held back saying so.
        "released-elsewhere": Example("app-update-released-elsewhere", _MERGED, APPLY, IDLE, APPLY),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the containers domain declares."""

    return (UPDATE,)
