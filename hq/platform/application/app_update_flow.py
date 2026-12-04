"""An app update's way from a newer release to running it, declared as a
sequence (``sequences.SequenceSpec``): the pull request Renovate opens, its
checks on GitHub, the approval that is the person's press, the preview on the
host, the merge on GitHub, the apply on the host and the health check after
it. Each step is read from the one record that holds it: the repository's
reading for the first two, and for the rest the operation each press queued,
filed under the update's identity."""

from dataclasses import dataclass
from datetime import datetime

from django.utils.text import capfirst

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .app_update_approval import APPLY as APPLY_PRESS, APPROVE as APPROVE_PRESS, apply_merged, run_ended
from .app_update_deployments import deployed, run_started
from .app_update_open import OPEN as OPEN_PRESS
from .app_updates import UpdateKind, UpdateState, of_app, update_state
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .containers.running import Container, containers
from .github_estate import check_state, check_step
from .labels import dotted, lower_first
from .moments import when
from .projection import read_once
from .quoted import Quoted
from .routes import reverse
from .sequences import PERSON, Example, Read, SequenceSpec, Step, StepSpec
from .tone import Tone
from .ui import ended
lazy from .action_links import READ_NOW_CAPABILITY
lazy from .app_update_approval import RECEIPT, REFUSED, pull_applied, waits_on
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_runs import CHECK
lazy from .resource_operations import OperationAsked, operation_asked, refusal
lazy from .work_runs import run_row, standing_of

# A step waiting on the steps before it, said in the words its declaration gives.
WAITING = Read(Standing(IDLE))
# Where an update HQ merged waits while GitHub's read still shows its pull request open.
UNREAD = "Waits on GitHub's read"


def _login_refused(state: UpdateState) -> Read:
    """The person's step while a machine the run logs in to refuses its login, in its finding's words."""

    return Read(Standing(FAILED, state.approval.held, word="Login refused"), yours=True)


# The kinds of update HQ moves through its steps; the rest a person moves by hand.
_MOVED = (UpdateKind.OPEN, UpdateKind.MERGED, UpdateKind.HELD, UpdateKind.UNOPENED)


@dataclass(frozen=True, slots=True)
class _Asked:
    """The operations of an update (``update_id``): while its pull request is
    open, the newest preview at its head and the merge and apply since; once
    merged, the newest apply, kept however it ended until a newer one."""

    preview: OperationRequest | None = None
    merge: OperationRequest | None = None
    apply: OperationRequest | None = None


def _asked(state: UpdateState) -> _Asked:
    if not state.identity or state.kind not in _MOVED:
        return _Asked()
    head = state.update.head if state.update else ""
    return read_once(f"app_update_flow.{state.identity}@{head}", lambda: _of(state.identity, head))


def _of(identity: str, head: str) -> _Asked:
    asked = UPDATE.filed().get(identity, ())
    applies = (each for each in asked if each.action == "run" and CHECK not in (each.input or {}))
    if not head:
        return _Asked(apply=next(applies, None))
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
    return _Asked(preview, merge, apply if merge is not None else None)


def _ran(operation: OperationRequest, *, ended: str = "") -> Standing:
    """A step that is a run, as every list of work says it, said ``ended``
    with where it stopped once it ended badly."""

    run = run_row(operation)
    standing = standing_of(run)
    if standing.state != FAILED and not ended:
        return standing
    task, said = run.stopped
    # A note worded from its readings says their records to act on already.
    # A task's warning says where a run that failed went wrong; one that ended well stands beside its task.
    evidence = run.evidence
    amiss = () if said == evidence.told else (*evidence.amiss, *(evidence.warned if standing.state == FAILED else ()))
    lines = (said, *(line for line, _tone in amiss))
    # What the playbook said in its own words stays apart from HQ's.
    stated = Quoted(dotted(*(line for line in lines if isinstance(line, Quoted))))
    words = (f"At “{task}”" if task else "", *(line for line in lines if not isinstance(line, Quoted)))
    return Standing(
        FAILED, dotted(*words), since=standing.since, word=ended or standing.label, url=standing.url, stated=stated
    )


def _ended_badly(asked: _Asked) -> bool:
    """Whether the newest approval stopped before its merge landed, so the person may approve again."""

    last = asked.merge or asked.preview
    stands = standing_of(run_row(last)).state if last is not None else IDLE
    return stands == FAILED or (asked.merge is None and stands == DONE)


def _pull_request(state: UpdateState) -> Read | None:
    if state.kind not in _MOVED:
        return None
    if state.kind == UpdateKind.MERGED:
        return Read(Standing(DONE, note=f"In {state.managed.repository}", word="Merged"))
    if (update := state.update) is not None:
        return Read(Standing(DONE, word=f"{update.label} opened", url=update.url))
    return Read(state.pull or Standing(IDLE), yours=True)


def _checks(state: UpdateState) -> Read | None:
    if state.kind == UpdateKind.MERGED or state.kind not in _MOVED:
        return None
    if (update := state.update) is None:
        return WAITING
    said = update.checks.state if update.checks else ""
    word, at = check_state(said) if said else ("None reported", IDLE)
    parts = tuple(map(check_step, update.check_runs))
    passed = f"{sum(part.done for part in parts)} of {len(parts)} passed" if parts else ""
    return Read(Standing(at, note=passed or update.checks_said.why, word=word), parts)


def _approve(state: UpdateState) -> Read | None:
    if state.kind == UpdateKind.MERGED or state.kind not in _MOVED:
        return None
    asked = _asked(state)
    if (asked.preview or asked.merge) is not None and not _ended_badly(asked):
        return Read(Standing(DONE, word="Approved"))
    if state.approval.adopt:
        return Read(
            Standing(IDLE, state.approval.held, word="Needs a playbook", url=reverse("control_plane:playbooks")),
            yours=True,
        )
    if state.approval.login:
        return _login_refused(state)
    if state.kind == UpdateKind.OPEN and not state.approval.held:
        return Read(Standing(IDLE, state.approval.said, word="Yours now"), yours=True)
    return Read(Standing(IDLE), yours=True)


def _preview(state: UpdateState) -> Read | None:
    if state.kind == UpdateKind.MERGED or state.kind not in _MOVED:
        return None
    preview = _asked(state).preview
    if preview is None:
        return WAITING
    if preview.state == OperationRequest.State.SUCCEEDED:
        return Read(Standing(DONE, _receipts(preview), word="Passed", url=run_row(preview).url))
    return Read(_ran(preview, ended="" if preview.state in UNENDED else "Failed"))


def _receipts(run: OperationRequest) -> str:
    """What each machine's last pull proved, as ``run`` stated it: how much its apply releases there."""

    return dotted(
        *(
            f"{reading.host}: {said}"
            for reading in run_row(run).evidence.readings
            if reading.kind == RECEIPT
            for _title, said, _tone in reading.records
        )
    )


def _merge(state: UpdateState) -> Read | None:
    if state.kind == UpdateKind.MERGED or state.kind not in _MOVED:
        return None
    asked = _asked(state)
    if asked.merge is None:
        refused = refusal(asked.preview)
        return Read(refused) if refused is not None else WAITING
    merge = asked.merge
    if merge.state in UNENDED:
        standing = _ran(merge)
        return Read(
            Standing(standing.state, dotted(standing.note, waits_on(merge)), standing.since, word=standing.label)
        )
    if merge.state == OperationRequest.State.SUCCEEDED:
        return Read(Standing(DONE, word="Done", url=state.update.url if state.update else ""))
    result = merge.result or {}
    word, why = REFUSED.get(str((result.get("status") or {}).get("refused") or "")) or (
        "Failed",
        str(result.get("message") or ""),
    )
    return Read(Standing(FAILED, note=why or "GitHub gave no reason", word=word))


def merge_unread(state: UpdateState) -> bool:
    """Whether HQ merged the update and its apply ended, while GitHub's read
    still shows its pull request open: no apply is asked again until a read
    shows the merge, so reading GitHub again is the person's step."""

    apply = _asked(state).apply if state.kind == UpdateKind.OPEN else None
    return apply is not None and apply.state not in UNENDED


def _apply(state: UpdateState) -> Read | None:
    if state.kind not in _MOVED:
        return None
    read = _applied(state)
    if not (read.yours and merge_unread(state)):
        return read
    said = read.standing
    unread = Standing(FAILED, dotted(said.label, said.note), said.since, word=UNREAD, url=said.url)
    return Read(unread, read.parts, yours=True, takes=READ_NOW_CAPABILITY)


def _applied(state: UpdateState) -> Read:
    asked = _asked(state)
    if asked.apply is None:
        if (refused := refusal(asked.merge)) is not None:
            return Read(refused)
        if state.kind == UpdateKind.MERGED and state.approval.login:
            return _login_refused(state)
        if state.kind == UpdateKind.MERGED:
            return Read(
                Standing(IDLE, state.approval.said, word="Waiting" if state.approval.held else "Yours now"), yours=True
            )
        return WAITING
    apply = asked.apply
    # Each machine's deployment on GitHub, as GitHub says it stands.
    parts = deployed(apply)
    if apply.state in UNENDED:
        return Read(_ran(apply), parts)
    if apply.state != OperationRequest.State.SUCCEEDED:
        return Read(_ran(apply, ended="Failed"), parts, yours=True)
    # Applied only where every machine's pull released every app.
    if not pull_applied(run_row(apply).evidence.stated):
        return Read(_ran(apply, ended="Incomplete"), parts, yours=True)
    # Applied only once each container read since runs what the update moves it to.
    if behind := [item for item in _read_since(_items(state), apply.completed_at) if state.behind(item)]:
        said = dotted(*(f"{item.running.name} runs {item.standing.tag}" for item in behind))
        return Read(Standing(FAILED, said, word="Incomplete", url=run_row(apply).url), parts, yours=True)
    return Read(Standing(DONE, word="Done", url=run_row(apply).url), parts)


def _items(state: UpdateState) -> tuple[Container, ...]:
    """The containers ``state``'s update moves."""

    return state.update.containers if state.update else of_app(state.managed.repository, state.managed.app)


def _read_since(items: tuple[Container, ...], moment: datetime) -> list[Container]:
    """Those of ``items`` HQ read after ``moment``."""

    return [item for item in items if item.running.observed_at and item.running.observed_at > moment]


def _health(state: UpdateState) -> Read | None:
    """What each container it moves says of itself once its apply ended,
    however it ended, as HQ last read it: its own health check while it
    runs, else the state it stopped in; waiting until a read after it ended."""

    if state.kind not in _MOVED:
        return None
    apply = _asked(state).apply
    if apply is None or apply.state in UNENDED:
        return WAITING
    items = _items(state)
    read = _read_since(items, apply.completed_at)
    if not read or len(read) < len(items):
        return Read(Standing(IDLE, word="Once HQ reads it after the apply"))
    said = [(item, item.running.check if item.running.state.running else item.running.state) for item in read]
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
    if not state.flow.at_work or (operation := asked.apply or asked.merge or asked.preview) is None:
        return None
    step = state.flow.at or state.flow.steps[-1]
    said = f"{step.title} {lower_first(step.line)}"
    message = ended(f"Already asked. {said}" if step.live else said)
    return operation_asked(operation, queued=False, standing=step.standing, message=message)


def _press(state: UpdateState) -> str:
    return press.capability if (press := state.press) else ""


def _about(state: UpdateState) -> str:
    return f"Update {state.move}" if state.move else "Update"


def _subjects() -> dict[str, UpdateState]:
    """Each container whose update HQ moves through its steps, by its address, ``machine:container``."""

    states = ((item.address, update_state(item)) for item in containers())
    return {address: state for address, state in states if state.kind in _MOVED}


# The example estate's containers, by the step each seed leaves its update at.
_UPDATED, _MERGED, _HELD = "docker-host-01:home-automation", "docker-host-01:immich", "docker-host-01:jellyfin"

PULL_REQUEST = StepSpec("Pull request", _pull_request, GITHUB, takes=OPEN_PRESS)
CHECKS = StepSpec("Checks", _checks, GITHUB)
APPROVE = StepSpec("Approve", _approve, PERSON, waiting="Yours, once checks pass", takes=APPROVE_PRESS)
PREVIEW = StepSpec("Preview", _preview, HOST, waiting="After you approve")
MERGE = StepSpec("Merge", _merge, GITHUB, waiting="After the preview")
APPLY = StepSpec("Apply", _apply, HOST, waiting="After it merges", takes=APPLY_PRESS)
HEALTH = StepSpec("Health check", _health, HOST, waiting="After it applies")

UPDATE = SequenceSpec(
    "app_update",
    (PULL_REQUEST, CHECKS, APPROVE, PREVIEW, MERGE, APPLY, HEALTH),
    about=_about,
    subjects=_subjects,
    press=_press,
    follow_ons={OperationRequest.Action.RUN: run_ended, OperationRequest.Action.MERGE: apply_merged},
    starts={OperationRequest.Action.RUN: run_started},
    filed_as=lambda state: state.identity,
    examples={
        "held": Example("app-updates", _HELD, PULL_REQUEST, IDLE, PULL_REQUEST),
        "asked": Example("app-update-asked", _HELD, PULL_REQUEST, RUNNING),
        "opening": Example("app-update-running", _HELD, PULL_REQUEST, RUNNING),
        "opened": Example("app-update-opened", _HELD, PULL_REQUEST, RUNNING),
        "not-opened": Example("app-update-failed", _HELD, PULL_REQUEST, FAILED, PULL_REQUEST),
        "checks-running": Example("app-update-checks-running", _UPDATED, CHECKS, RUNNING, APPROVE),
        "to-approve": Example("app-updates", _UPDATED, APPROVE, IDLE, APPROVE),
        "previewing": Example("update-queued", _UPDATED, PREVIEW, QUEUED),
        "preview-failed": Example("update-preview-failed", _UPDATED, PREVIEW, FAILED, APPROVE),
        # Its machine refused the login the preview plays as, so it is refused before it is asked.
        "login-refused": Example("update-login-refused", _UPDATED, APPROVE, FAILED, APPROVE),
        "applying": Example("update-applying", _UPDATED, APPLY, RUNNING),
        "not-applied": Example("update-not-applied", _UPDATED, APPLY, FAILED, APPLY),
        # A commit merged since that leaves the app alone keeps its failed apply on its card.
        "not-applied-merged-since": Example("update-not-applied-merged-since", _UPDATED, APPLY, FAILED, APPLY),
        "applied": Example("update-applied", _UPDATED),
        # Its run ended well, yet the container HQ read since runs the release before: apply it again.
        "applied-behind": Example("update-applied-behind", _UPDATED, APPLY, FAILED, APPLY),
        # The same, its merge not yet read from GitHub: reading GitHub again moves it on.
        "merge-unread": Example("update-merge-unread", _UPDATED, APPLY, FAILED, APPLY),
        "merged": Example("app-updates", _MERGED, APPLY, IDLE, APPLY),
    },
)


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows the containers domain declares."""

    return (UPDATE,)
