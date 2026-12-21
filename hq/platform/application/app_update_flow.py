"""An app update's way from a newer release to running it, declared as a
sequence (``sequences.SequenceSpec``): the pull request Renovate opens, its
checks on GitHub, the approval that is the person's press, the merge on
GitHub, the apply on the host and the health check after it. Each step is
read from the one record that holds it: the repository's reading for the
first two, and for the rest the operation each press queued, filed under the
update's identity."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .app_update_approval import APPLY as APPLY_PRESS, APPROVE as APPROVE_PRESS, apply_merged, run_ended
from .app_update_deployments import deployed, run_started
from .app_update_open import OPEN as OPEN_PRESS, fix_of, proposed
from .app_updates import UpdateKind, UpdateState, app_updates, of_app, update_state
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, UNSTATED, Standing
from .containers.running import Container, containers
from .github_estate import NO_CAUSE, check_state, check_step
from .images import ImageRef
from .labels import capfirst, dotted, say
from .moments import when
from .projection import projected
from .quoted import Quoted
from .routes import reverse
from .sequences import PERSON, Example, Holds, Read, SequenceSpec, Step, StepSpec
from .tone import Phrase, Tone
from .ui import ended
lazy from .app_update_approval import REFUSED, pull_applied, waits_on
lazy from .containers.findings import UPDATE as IMAGE_UPDATE
lazy from .findings.steps import Does
lazy from .history import asked_by
lazy from .resource_operations import THEN, OperationAsked, operation_asked, refusal
lazy from .topology_estate import machine_nodes
lazy from .work_runs import run_rows, standing_of

if TYPE_CHECKING:
    from .findings.model import Finding
    from .work_runs import WorkRun

# A step waiting on the steps before it, said in the words its declaration gives.
WAITING = Read(Standing(IDLE))


def _login_refused(state: UpdateState) -> Read:
    """The person's step while a machine the run logs in to refuses its login, in its finding's words."""

    return Read(Standing(FAILED, state.unoffered, word="Login refused"), yours=True)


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
    open, the newest merge at its head and the apply since; once merged, the
    newest apply, kept however it ended until a newer one. Each is read once
    as the row every list of work draws (``run``)."""

    merge: OperationRequest | None = None
    apply: OperationRequest | None = None
    rows: Mapping[str, WorkRun] = field(default_factory=dict)
    # Who pressed Approve, as the audit row that queued the merge records it.
    approver: str = ""

    def run(self, operation: OperationRequest) -> WorkRun:
        return self.rows[str(operation.pk)]


def _asked(state: UpdateState) -> _Asked:
    # Only an update HQ moves has an identity its operations are filed under.
    if not state.identity:
        return _Asked()
    head = state.update.head if state.update else ""
    return _of(state.identity, head)


@projected
def _of(identity: str, head: str) -> _Asked:
    asked = UPDATE.filed().get(identity, ())
    applies = (each for each in asked if each.action == "run")
    if not head:
        return _read(apply=next(applies, None))
    merge = next(
        (each for each in asked if each.action == "merge" and (each.input or {}).get("head_sha") == head), None
    )
    if merge is None:
        return _Asked()
    return _read(merge, next((each for each in applies if each.created_at >= merge.created_at), None))


def _read(merge: OperationRequest | None = None, apply: OperationRequest | None = None) -> _Asked:
    found = [each.pk for each in (merge, apply) if each is not None]
    operations = OperationRequest.objects.filter(pk__in=found).select_related("resource")
    rows = run_rows(operations) if found else []
    approver = asked_by(OperationRequest, (merge,)).get(str(merge.pk)) if merge is not None else None
    return _Asked(merge, apply, {row.id: row for row in rows}, approver.named if approver else "")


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
    words = (task, *(line for line in lines if not isinstance(line, Quoted)))
    return Standing(
        FAILED, str(dotted(*words)), since=standing.since, word=ended or standing.label, url=standing.url, stated=stated
    )


def _ended_badly(asked: _Asked) -> bool:
    """Whether the newest approval's merge failed, so the person may approve again."""

    return asked.merge is not None and standing_of(asked.run(asked.merge)).state == FAILED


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
        # A failure leads to the page that shows it, unless a part already
        # does: the failing check's run among them. A refusal HQ knows says
        # what is wrong in its words; any other names the failing checks
        # once, beside what they said as written.
        url = "" if any(part.standing.url == checks.run for part in parts) else checks.run
        if (known := checks.refused) is not None:
            return Read(Standing(at, note=known.said, word=word, url=url), parts)
        failing = get_text_list(update.checks.failing, "and")
        stated = Quoted(checks.why) if checks.why != NO_CAUSE else UNSTATED
        return Read(Standing(at, word=f"{word} at {failing}" if failing else word, url=url, stated=stated), parts)
    passed = f"{sum(part.done for part in parts)} of {len(parts)} passed" if parts else ""
    return Read(Standing(at, note=passed, word=word), parts)


def _approve(state: UpdateState) -> Read:
    asked = _asked(state)
    if asked.merge is not None and not _ended_badly(asked):
        at = asked.merge.created_at
        by = say(t"By {Phrase(asked.approver)}, {when(at)}") if asked.approver else ""
        return Read(Standing(DONE, by, since=at, word="Approved"))
    if asked.merge is None and (fixed := _fixed(state)) is not None:
        return fixed
    if state.approval.adopt:
        return Read(
            Standing(IDLE, state.unoffered, word="Needs a playbook", url=reverse("control_plane:playbooks")),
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
    nothing refused its merge; else stopped, saying why, and theirs to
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


def _merge(state: UpdateState) -> Read:
    asked = _asked(state)
    if (merge := asked.merge) is None:
        return WAITING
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
    return Read(
        Standing(FAILED, note=why or "GitHub gave no reason", word=word, url=state.update.url if state.update else "")
    )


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
    if behind := [item for item in _read_since(_items(state), apply) if _behind(item)]:
        said = str(dotted(*(f"{item.running.name} runs {item.standing.tag}" for item in behind)))
        return Read(Standing(FAILED, said, word="Incomplete", url=run.url), parts, yours=True)
    return Read(Standing(DONE, word="Done", url=run.url), parts)


def _items(state: UpdateState) -> tuple[Container, ...]:
    """The containers ``state``'s update moves: every app's its pull request moves, while it is open."""

    if (update := state.update) is not None:
        return tuple(
            item for each in app_updates() if each.pull_request == update.pull_request for item in each.containers
        )
    assert state.managed is not None  # noqa: S101 - an update with no pull request moved is in a repository HQ manages
    return of_app(state.managed.repository, state.managed.app)


def _behind(item: Container) -> bool:
    """Whether ``item`` runs a release before the one its own update moves it to."""

    return (state := update_state(item)) is not None and state.behind(item)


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
        # Waiting its turn on HQ's next read: work under way, which its row follows, never yet the person's.
        return Read(Standing(QUEUED, since=apply.completed_at, word="Once HQ reads it after the apply"))
    released = [item for item in read if not _behind(item)]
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
    lines, operation = state.lines, asked.apply or asked.merge
    if lines is None or not state.flow.at_work or operation is None:
        return None
    step = lines.step
    said = str(dotted(step.said, step.detail))
    message = ended(f"Already asked. {said}" if step.live else said)
    return operation_asked(operation, queued=False, standing=step.standing, message=message, run=asked.run(operation))


def _subjects(_holds: Holds) -> dict[str, UpdateState]:
    """Each update HQ moves through its steps, by the subject its way is keyed
    by (``UpdateState.way``): one for every container it moves."""

    subjects: dict[str, UpdateState] = {}
    for item in containers():
        if (state := update_state(item)) is not None and _moved(state):
            subjects.setdefault(state.way, state)
    return subjects


def _row_of(finding: Finding) -> str:
    """The update a container's ``Update available`` finding is the row of,
    by the identity its work is filed under: the update of the container
    the finding leads with, on the machine it is about."""

    return _moving().get((finding.subject, finding.part), "") if finding.rule == IMAGE_UPDATE else ""


@projected
def _moving() -> dict[tuple[str, str], str]:
    """The identity of each update HQ moves, by its container's machine node and name."""

    machine = machine_nodes()
    return {
        (machine(item.machine.name), item.running.name): state.identity
        for item in containers()
        if (state := update_state(item)) is not None and _moved(state)
    }


def _about(state: UpdateState) -> str:
    """What its way is of, the same on every page that draws it and in every
    state, its apply's work included (``_moved_about``): the app it moves and
    the release it moves it to, else the pull request that moves them all."""

    if state.update is not None and len(_items(state)) > 1:
        return f"Update {state.update.pull_request}"
    app = state.update.app if state.update is not None else state.managed.app if state.managed else ""
    return (
        _titled([(app, state.target)]) if app and state.target else f"Update {state.move}" if state.move else "Update"
    )


def _titled(moves: list[tuple[str, str]]) -> str:
    """An update's title, by each app it moves and the release it moves it to."""

    return f"Update {get_text_list([f'{app} to {_tag(target)}' for app, target in moves], 'and')}"


# The example estate's updates, by the subject each seed leaves its way at
# (``UpdateState.way``): an open pull request, an app merged and not applied,
# and Renovate's branch it holds.
_UPDATED, _APPLYING, _MERGED = "example/homelab#58", "example/homelab:home-automation", "example/homelab:immich"
# An update once applied is no subject: its row is its work's, by the identity it is filed under.
_APPLIED = "home-automation@0c7d0dee6307"
_HELD, _SOURCE, _FIX = "example/homelab@renovate/jellyfin", "example/homelab#61", "example/homelab#64"

PULL_REQUEST = StepSpec("Pull request", _pull_request, GITHUB, takes=OPEN_PRESS, applies=_moved)
CHECKS = StepSpec("Checks", _checks, GITHUB, applies=_opening, asked=PULL_REQUEST)
APPROVE = StepSpec("Approve", _approve, PERSON, takes=APPROVE_PRESS, applies=_opening)
MERGE = StepSpec("Merge", _merge, GITHUB, applies=_opening, asked=APPROVE_PRESS)
APPLY = StepSpec("Apply", _apply, HOST, takes=APPLY_PRESS, applies=_moved)
HEALTH = StepSpec("Health check", _health, HOST, applies=_moved, asked=OperationRequest.Action.RUN)


def _tag(target: str) -> str:
    """A release an update moves to, by its tag where its reference names one."""

    ref = ImageRef.parse(target)
    return ref.tag if ref is not None and ref.tag else target


def _moved_about(work: tuple[OperationRequest, ...]) -> str:
    """What an update its apply moved on is about: each app it moved and the
    release it moved it to, as its approval carried them to its merge."""

    carried = (each.input.get(THEN, {}).get("targets") for each in work)
    targets = next((list(found) for found in carried if found), [])
    moved = [(app, target) for app, target in targets if target]
    return _titled(moved) if moved else ""


UPDATE = SequenceSpec(
    "app_update",
    (PULL_REQUEST, CHECKS, APPROVE, MERGE, APPLY, HEALTH),
    about=_about,
    subjects=_subjects,
    press=lambda state: Does(state.action.capability, state.action.target) if state.action else None,
    follow_ons={
        OperationRequest.Action.RUN: run_ended,
        OperationRequest.Action.MERGE: apply_merged,
        OperationRequest.Action.PROPOSE: proposed,
    },
    starts={OperationRequest.Action.RUN: run_started},
    filed_as=lambda state: state.identity,
    row_of=_row_of,
    moved_on=APPLY,
    moved_about=_moved_about,
    examples={
        "held": Example("app-updates", _HELD, PULL_REQUEST, IDLE, PULL_REQUEST),
        "asked": Example("app-update-asked", _HELD, PULL_REQUEST, RUNNING),
        "opening": Example("app-update-running", _HELD, PULL_REQUEST, RUNNING),
        "opened": Example("app-update-opened", _HELD, PULL_REQUEST, RUNNING),
        "not-opened": Example("app-update-failed", _HELD, PULL_REQUEST, FAILED, PULL_REQUEST),
        "checks-running": Example("app-update-checks-running", _UPDATED, CHECKS, RUNNING, APPROVE, row="waiting"),
        "checks-failed": Example("app-update-checks-failed", _UPDATED, CHECKS, FAILED, APPROVE, row="yours"),
        # Its image scan refused the new image: nothing is anyone's until its publisher builds a fixed one.
        "scan-refused": Example("app-update-scan-refused", _UPDATED, CHECKS, FAILED, APPROVE),
        "to-approve": Example("app-updates", _UPDATED, APPROVE, IDLE, APPROVE, row="approve"),
        # Another run working on its machine holds the press until it ends.
        "approve-held": Example("update-approve-held", _UPDATED, APPROVE, IDLE, APPROVE, row="waiting"),
        # A change to the sources its host builds its image from is approved as a pin's is.
        "source-to-approve": Example("app-update-source", _SOURCE, APPROVE, IDLE, APPROVE, row="approve"),
        # A fix's press is its approval: it waits on its checks, and one failing ends it, pressed again.
        "fix-checking": Example("fix-checking", _FIX, CHECKS, RUNNING, row="waiting"),
        "fix-checks-failed": Example("fix-checks-failed", _FIX, CHECKS, FAILED, APPROVE, row="yours"),
        "merging": Example("update-merging", _UPDATED, MERGE, QUEUED, row="waiting"),
        # Its machine refused the login the apply plays as, so it is refused before it is asked.
        "login-refused": Example("update-login-refused", _UPDATED, APPROVE, FAILED, APPROVE, row="yours"),
        "applying": Example("update-applying", _UPDATED, APPLY, RUNNING, row="waiting"),
        # One pull request moves two apps: one way, whose one apply moves both.
        "applying-paired": Example("update-applying-paired", _UPDATED, APPLY, RUNNING, row="waiting"),
        # An older pull request of the same app, from the pin the merge moved off, moves nothing.
        "applying-beside-stale": Example("update-applying-beside-stale", _APPLYING, APPLY, RUNNING, row="waiting"),
        "not-applied": Example("update-not-applied", _APPLYING, APPLY, FAILED, APPLY, row="run"),
        # A commit merged since that leaves the app alone keeps its failed apply on its card.
        "not-applied-merged-since": Example(
            "update-not-applied-merged-since", _APPLYING, APPLY, FAILED, APPLY, row="run"
        ),
        # Its run ended well, yet the container HQ read since runs the release before: apply it again.
        "applied-behind": Example("update-applied-behind", _APPLYING, APPLY, FAILED, APPLY, row="run"),
        # Approved, merged, and its apply queued behind the runs on its machine.
        "apply-queued": Example("update-apply-queued", _APPLYING, APPLY, QUEUED, row="waiting"),
        # Applied: its container runs the release it moved to, so its row says the apply for a while.
        # Applied, its Health check waits on HQ's next read of its containers.
        "health-unread": Example("update-applied-unread", _APPLYING, HEALTH, QUEUED, row="waiting"),
        "applied": Example("update-applied", _APPLIED, row="yours"),
        "merged": Example("app-updates", _MERGED, APPLY, IDLE, APPLY, row="run"),
        # Another playbook releases it on its machine, so its apply is held back saying so.
        "released-elsewhere": Example("app-update-released-elsewhere", _MERGED, APPLY, IDLE, APPLY, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the containers domain declares."""

    return (UPDATE,)
