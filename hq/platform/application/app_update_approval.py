"""Approving an app update: one press merges the pull request at the head a
person saw, then applies the merge where the app runs.

The merge is the controller's (``github.pull_request``'s ``merge``); the
apply is a run of the adopted playbook that fixes an image update and takes
the commit to apply as its ``revision``. The merge carries the apply in its
input (``THEN``), queued once it ends (``resource_operations.follow``). What
binds them and what each may do: docs/Architecture.md, "Approving an app update".
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Annotated, Any, Final, NamedTuple

from django.db import transaction
from django.utils.text import get_text_list
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hq.domains.control_plane.models import ManagedResource, OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_adapters.github import COMMIT, PULL_REQUEST_KIND, REPOSITORY
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND as OPEN_PULL_REQUEST, REPOSITORY_KINDS
lazy from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import own_operation

from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec, Named, Refused, RefusedWhen
from .projection import projected
from .record_errors import HostRefusal, PolicyError, RecordNotFound, Sentence, worded
from .records.fields import RecordId
from .resource_operations import (
    ACTION_CAPABILITY,
    REFUSED as REFUSAL,
    THEN,
    OperationAsked,
    acting_for,
    queue_carried,
    request_merge,
)
from .run_readings import Stated, StatedKind
from .security import Capability
from .tone import Tone
from .ui import counted, ended
from .workflow_contracts import ActionLink
lazy from . import app_update_deployments as deployments, cadence
lazy from .absence import NoneHeld, Unreadable
lazy from .app_update_flow import UPDATE as SEQUENCE, again
lazy from .app_updates import (
    Approval,
    AppUpdate,
    UpdateState,
    app_updates,
    managed_by,
    merged_as,
    merged_of,
    update_state,
)
lazy from .approval_review import ChangePreview
lazy from .approval_subjects import ApprovalSubject, every_call
lazy from .automation_manifest import REVISION_INPUT as REVISION, OperationManifest
lazy from .automation_runs import (
    may_run,
    operation_registry,
    queue_follow_up,
    queue_run,
)
lazy from .automation_verdict import CHANGED, held_words, outdated, run_verdict, runnable
lazy from .cadence import controller_standing
lazy from .capabilities import Consented, consent
lazy from .containers.findings import UPDATE
lazy from .containers.running import Container
lazy from .findings.model import opens
lazy from .github_estate import repositories
lazy from .images import ImageRef
lazy from .infrastructure import ManagedResourceCommand, save_carried, save_managed_resource, suggest_key
lazy from .instance_rows import Carried, Move, carried
lazy from .labels import capfirst, dotted, short_commit
lazy from .machines import served_by
lazy from .payload_words import changed_words
lazy from .playbook_reach import LoginRefused
lazy from .security import held_now
lazy from .web_addresses import web_url

_COMMIT = re.compile(COMMIT)


@dataclass(frozen=True, slots=True)
class ApproveUpdateCommand:
    """The update to approve, at the head commit you reviewed."""

    repository: Annotated[
        str, Field(pattern=REPOSITORY, max_length=140), Describe("The repository it is open in, as owner/name.")
    ]
    number: Annotated[RecordId, Describe("Its pull request's number.")]
    head_sha: Annotated[
        str,
        Field(pattern=COMMIT),
        Describe("The head commit you reviewed.", api="The update's `head`; a head that moved since is refused."),
    ]


# The page a playbook is adopted on, as its refusal names it.
PLAYBOOKS: Final = "Playbooks"
APPROVE = ACTION_CAPABILITY[OperationRequest.Action.MERGE]
APPLY = "app_update.apply"


def applier() -> OperationManifest:
    """The one adopted playbook that applies a merged app update: it fixes an
    image update and takes the commit to apply. Refused for none, and for
    more than one, which HQ never chooses between."""

    found = [
        manifest
        for manifest in operation_registry().values()
        if UPDATE in manifest.fixes and REVISION in manifest.input_type.model_fields
    ]
    if not found:
        raise PolicyError(f"No adopted playbook applies app updates. Adopt one on {PLAYBOOKS}.")
    if len(found) > 1:
        raise PolicyError(
            f"{counted(len(found), 'adopted playbook applies', 'adopted playbooks apply')} an app update. Adopt only one."
        )
    return found[0]


def _updates(command: ApproveUpdateCommand) -> tuple[AppUpdate, ...]:
    """The open update of each app the pull request moves."""

    return tuple(
        update for update in app_updates() if (update.repository, update.number) == (command.repository, command.number)
    )


def _measured(command: ApproveUpdateCommand, _target: object = None) -> ApprovalSubject | None:
    """What an approval is of: the head, every pin before and after, what the
    new pins fix and bring, and the run that applies the merge, so a moved
    head, a changed pin or a new adoption stales it."""

    updates = _updates(command)
    if not updates:
        return None
    try:
        manifest = applier()
        then = _bound(manifest, applied_on(manifest, _moved(updates)))
    except PolicyError:
        then = None
    # The open pull request, by the `owner/name#number` its reading is titled.
    return ApprovalSubject(
        OPEN_PULL_REQUEST,
        f"{command.repository}#{command.number}",
        {
            "head": updates[0].head,
            "pins": [
                {
                    "app": update.app,
                    "service": pin.service,
                    "before": pin.before.reference() if pin.before else "",
                    "after": pin.after.reference(),
                    "digest": pin.digest,
                }
                for update in updates
                for pin in update.pins
            ],
            "fixes": sorted({str(each.get("id", "")) for update in updates for each in update.fixes}),
            "brings": sorted({str(each.get("id", "")) for update in updates for each in update.brings}),
            THEN: then,
        },
    )


# The pull request's own view of every file it changes, as GitHub names its tab.
FILES = "Files changed"


# What an apply interrupts while a container restarts, by what the container
# does for each name (``machines.Serving``), in the words that say it.
_INTERRUPTS = {"serves": "serving", "resolves": "resolving", "routes": "routing"}


def interrupted(items: tuple[Container, ...]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """What applying ``items`` briefly interrupts as each restarts: the names
    each serves, resolves or routes, by that word (``_INTERRUPTS``)."""

    serving = served_by()
    found: dict[str, set[str]] = {}
    for item in items:
        held = serving.get((item.machine.name, item.running.name))
        for does, names in (("serves", held.names), *held.through) if held else ():
            found.setdefault(_INTERRUPTS[does], set()).update(names)
    return tuple((doing, tuple(sorted(names))) for doing, names in sorted(found.items()) if names)


def _shown(held: Any) -> ChangePreview:
    """Each pin it moves and what applying it interrupts, and the files it
    changes one link away, on GitHub."""

    pins = {
        f"{pin.get('app', '')} {pin.get('service', '')}".strip(): _releases(pin.get("before"), pin.get("after"))
        for pin in held.baseline.get("pins") or ()
    }
    moved = changed_words({pin: was for pin, (was, _now) in pins.items()}, {pin: now for pin, (_, now) in pins.items()})
    # A service named as its app is said once.
    moved = tuple(replace(row, label=" ".join(dict.fromkeys(row.label.split()))) for row in moved)
    # Its subject is the pull request, `owner/name#number`, whose files GitHub shows under its address.
    update = next((each for each in app_updates() if f"{each.repository}#{each.number}" == held.resource_key), None)
    stops = {f"Interrupts {doing}": names for doing, names in interrupted(update.containers if update else ())}
    # What it interrupts is no value of it, so it has no kind of change.
    interrupts = tuple(replace(row, change="") for row in changed_words({}, stops))
    pull = web_url(update.url) if update else ""
    return ChangePreview(
        label="Would change",
        rows=(*moved, *interrupts),
        lines=(),
        more_label=FILES if pull else "",
        more_url=f"{pull}/files" if pull else "",
    )


def _releases(before: Any, after: Any) -> tuple[str, str]:
    """A pin's two sides, which the consent holds whole, each said as the
    release it names, or whole where both name one release at another digest."""

    was, now = (image.said if (image := ImageRef.parse(side)) else "" for side in (before, after))
    return (was, now) if was != now else (str(before or ""), str(after or ""))


def _declared(
    spec: dict[str, Any], save: Callable[[ManagedResourceCommand, ManagedResource | None], None]
) -> ManagedResource:
    """The pull request's record, at the head approved, written by ``save``."""

    current = (
        ManagedResource.objects.select_for_update()
        .filter(kind=PULL_REQUEST_KIND, spec__repository=spec["repository"], spec__number=spec["number"])
        .first()
    )
    key = current.key if current else suggest_key(PULL_REQUEST_KIND, spec)
    save(ManagedResourceCommand(key=key, kind=PULL_REQUEST_KIND, spec=spec), current)
    return ManagedResource.objects.select_for_update().get(key=key)


def _parameters(manifest: OperationManifest, revision: str) -> dict[str, Any]:
    try:
        return manifest.input_type.model_validate({REVISION: revision}).model_dump(mode="json")
    except ValidationError as refused:
        raise PolicyError("The playbook refused the commit as its revision, so nothing ran.") from refused


def opened_in(repository: str, pull_request: str, branch: str) -> WorkflowInstance | None:
    """The open instance that moves the pull request ``pull_request`` names,
    or the fix HQ proposes from its ``branch``; None before any is filed."""

    for row in SEQUENCE.open().values():
        names = carried(row).names
        if names.get("repository") == repository and (
            names.get("pull_request") == pull_request or (branch and names.get("branch") == branch)
        ):
            return row
    return None


def merged_in(item: Container) -> WorkflowInstance | None:
    """The open instance that brought what its repository's default branch
    moves ``item`` to: the one moving its app to that pin, or, where none
    names it, whose merge made or is making the commit that changed it."""

    managed, (pin, commit) = managed_by(item), merged_as(item)
    for row in SEQUENCE.open().values():
        held = carried(row)
        if held.names.get("repository") != managed.repository:
            continue
        if (managed.app, pin) in {(move.what, move.pin) for move in held.moves} and (pin or _brings(row, held, commit)):
            return row
    return None


def _brings(row: WorkflowInstance, held: Carried, commit: str) -> bool:
    merging = any(each.completed_at is None for each in _merges(row))
    return merging or commit in (made_in(row), held.names.get("commit", ""))


def _merges(row: WorkflowInstance) -> list[OperationRequest]:
    return [each for each in row.runs if each.action == OperationRequest.Action.MERGE]


def made_in(row: WorkflowInstance) -> str:
    """The commit the newest merge in ``row`` made, "" before one did."""

    return next((sha for each in _merges(row) if (sha := _merge_commit(each))), "")


def _merge_commit(merge: OperationRequest) -> str:
    return str(((merge.result or {}).get("status") or {}).get("merge_sha") or "")


def moves_in(row: WorkflowInstance) -> tuple[Move, ...]:
    """What the update ``row`` is moves, as it was asked: a build by the
    commit its merge made, once it made one, which is what its host applies."""

    made = short_commit(made_in(row)) if made_in(row) else ""
    moves = carried(row).moves
    return tuple(each if each.pin or not made else each.model_copy(update={"after": made}) for each in moves)


@transaction.atomic
def approve_update(command: ApproveUpdateCommand, *, consented: Consented) -> OperationAsked:
    """Merge the update's pull request at the head reviewed, carrying the run
    that applies the merge where the app runs once GitHub made it."""

    manifest = _applier_for(consented)
    updates = _updates(command)
    if not updates:
        raise RecordNotFound("No open app update is that pull request.")
    if updates[0].head != command.head_sha:
        raise PolicyError("The update has a new head commit since you reviewed it. Review it again.")
    items = _moved(updates)
    if (repeated := _at_work(items)) is not None:
        return repeated
    hosts = applied_on(manifest, items)
    runnable(manifest, hosts)

    def save(declared: ManagedResourceCommand, current: ManagedResource | None) -> None:
        save_managed_resource(declared, consented=consented, current=current)

    pull, carries = _merging(manifest, updates, command.head_sha, hosts, save)
    row = opened_in(updates[0].repository, updates[0].pull_request, updates[0].branch)
    flow = SEQUENCE.flow(row.key if row is not None else updates[0].pull_request)
    return request_merge(pull, consented=consented, carries=carries, flow=flow)


def _merging(
    manifest: OperationManifest,
    updates: tuple[AppUpdate, ...],
    head: str,
    hosts: tuple[str, ...],
    save: Callable[[ManagedResourceCommand, ManagedResource | None], None],
) -> tuple[ManagedResource, dict[str, Any]]:
    """The merge of ``updates`` at ``head``: the pull request's record at
    that head, written by ``save``, and what it carries, the apply after it on ``hosts``."""

    repository, number = updates[0].repository, updates[0].number
    pull = _declared({"repository": repository, "number": number, "head_sha": head}, save)
    applies = SEQUENCE.then(**_bound(manifest, hosts), repository=repository)
    carries = {"head_sha": head, "apps": sorted({update.app for update in updates}), THEN: applies}
    return pull, carries


def merge_fix(asked: OperationRequest, head: str, carried: Mapping[str, Any]) -> OperationRequest | None:
    """Merge the fix HQ proposed (``app_update_open``) at ``head``, the
    commit HQ made, as the approval of the press ``asked`` is, once for that
    press and head: as its requester, carrying the apply on the machines and
    with the playbook the press fixed (``carried``). None while its checks
    or a run in its apply's way run; refused once they fail, which ends the
    press, where anything else would refuse an approval, or its requester may not run it."""

    updates = tuple(
        update
        for update in app_updates()
        if update.proposed and (update.repository, update.branch) == (carried.get("repository"), carried.get("branch"))
    )
    if not updates or updates[0].head != head or _at_work(_moved(updates)) is not None:
        return None
    for update in updates:
        # The one file HQ committed, and nothing beside it.
        if not update.whole or update.files != (carried.get("path"),):
            raise PolicyError("It changes more than the one file HQ committed. Review it on GitHub.")
        # A press is carried through one conclusion of its checks: a running
        # or unread one waits, and a failure ends it, never resumed on a pass.
        if update.checks is None or update.checks.state == "pending":
            return None
        if update.checks.state != "success":
            raise PolicyError("Its checks failed. Run them again, then press Fix again.")
        if reason := _unapprovable(update).why:
            raise PolicyError(reason)
    manifest, hosts = _approved_playbook(carried)
    if run_verdict(manifest, hosts) is not None:
        return None
    acting = acting_for(asked)
    may_run(manifest, held_now(acting))

    def save(declared: ManagedResourceCommand, current: ManagedResource | None) -> None:
        save_carried(declared, principal=acting, current=current)

    with own_operation(asked, operation=APPROVE, principal=acting):
        pull, carries = _merging(manifest, updates, head, hosts, save)
    once = f"fix:{asked.pk}:{head}"
    return queue_carried(pull, OperationRequest.Action.MERGE, asked=asked, once=once, carries=carries, follows=True)


def _approved_playbook(then: Mapping[str, Any]) -> tuple[OperationManifest, tuple[str, ...]]:
    """The playbook a step carries, refused unless it is still at the revision
    approved, and the machines it runs on, whose run's verdict its queueing asks."""

    if outdated(then):
        raise PolicyError(CHANGED)
    return operation_registry()[str(then["operation"])], tuple(str(host) for host in then.get("hosts") or ())


def _applier_for(consented: Consented) -> OperationManifest:
    """The playbook that applies an app update (``applier``), refused unless the person who consented may run it."""

    manifest = applier()
    may_run(manifest, consent(consented).principal)
    return manifest


def applies_on(items: tuple[Container, ...], *, consented: Consented) -> dict[str, Any]:
    """The playbook that would apply a change to ``items`` and the machines it
    runs on, as a press fixes them for the steps after it (``merge_fix``),
    refused as an approval of it would be."""

    manifest = _applier_for(consented)
    hosts = applied_on(manifest, items)
    runnable(manifest, hosts)
    return _bound(manifest, hosts)


def _at_work(items: tuple[Container, ...]) -> OperationAsked | None:
    """Where HQ's move of the update of ``items`` stands while it moves it (``again``), else None."""

    state = update_state(items[0]) if items else None
    return again(state) if state is not None else None


def _bound(manifest: OperationManifest, hosts: tuple[str, ...] | list[str]) -> dict[str, Any]:
    """The playbook as approved and the machines it runs on, which a run binds."""

    return {"operation": manifest.id, "revision": manifest.revision, "hosts": list(hosts)}


def _run_input(
    manifest: OperationManifest, revision: str, hosts: tuple[str, ...] | list[str], then: dict[str, Any]
) -> dict[str, Any]:
    """What a run of ``manifest`` at ``revision`` on ``hosts`` is queued with, carrying ``then``."""

    return {**_bound(manifest, hosts), "parameters": _parameters(manifest, revision), THEN: then}


def _moved(updates: tuple[AppUpdate, ...]) -> tuple[Container, ...]:
    """The containers ``updates`` move."""

    return tuple(item for update in updates for item in update.containers)


def applied_on(manifest: OperationManifest, items: tuple[Container, ...]) -> tuple[str, ...]:
    """The machines an update of ``items`` applies on: each one they run on,
    refused where the playbook may not run, or where its last pull there
    named the apps it releases and this is none of them. The playbook
    releases every app of the machine it runs on and refuses a commit that
    moves only apps the machine does not release, so it never runs anywhere
    else."""

    hosts = tuple(sorted({normalized_hostname(item.machine.name) for item in items}))
    if not hosts:
        raise PolicyError("HQ reads no container of the app, so it has no machine to apply it on.")
    if not all(manifest.admits(MACHINE_KIND, host) for host in hosts):
        raise PolicyError("The playbook that applies it does not run on every machine the app runs on.")
    releases = _pulls().apps
    for item in items:
        host, managed = normalized_hostname(item.machine.name), managed_by(item)
        if managed is not None and managed.app not in releases.get(host, (managed.app,)):
            raise ReleasedElsewhere("The playbook that applies it does not release it on the machine it runs on.")
    return hosts


class ReleasedElsewhere(PolicyError):
    """An app its machine's pull does not release: another playbook does."""


# The repository that holds an app's Compose files, and the app, as an
# update to apply or to open names them.
type Holder = Annotated[
    str,
    Field(pattern=REPOSITORY, max_length=140),
    Describe("The repository of the app's Compose files, as owner/name."),
]
type App = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=100),
    Describe("The directory that holds the app's Compose files."),
]


@dataclass(frozen=True, slots=True)
class ApplyUpdateCommand:
    """The app to apply at the head of its repository's default branch you saw."""

    repository: Holder
    app: App
    head_sha: Annotated[
        str,
        Field(pattern=COMMIT),
        Describe(
            "The default branch's head you saw.", api="The repository's `head`; a head that moved since is refused."
        ),
    ]


@transaction.atomic
def apply_update(command: ApplyUpdateCommand, *, consented: Consented) -> OperationAsked:
    """Run the playbook that applies app updates at the default branch's head,
    where a container of the app still runs a pin from before it."""

    manifest = _applier_for(consented)
    items = merged_of(command.repository, command.app)
    if not items:
        raise RecordNotFound("Every container of that app runs what its default branch pins.")
    if (repositories()[command.repository].head or {}).get("sha") != command.head_sha:
        raise PolicyError("Its default branch has a new head since you looked. Look again.")
    if (repeated := _at_work(items)) is not None:
        return repeated
    hosts = applied_on(manifest, items)
    then = SEQUENCE.then(repository=command.repository)
    row = merged_in(items[0])
    flow = SEQUENCE.flow(row.key if row is not None else f"{command.repository}:{command.app}")
    bound = _run_input(manifest, command.head_sha, hosts, then)
    return queue_run(manifest, bound, reason="", consented=consented, flow=flow)


def run_ended(run: OperationRequest, then: dict[str, Any]) -> dict[str, Any]:
    """What follows an apply once it ended, however it ended: a read of the
    containers it may have moved, so its health check says now what it left
    them as."""

    cadence.ask(reads=CONTAINER_CHANGED)
    # Its own savepoint, so a refused deployment keeps the read and says itself as ``follow`` does.
    try:
        with transaction.atomic():
            return deployments.asked(run, "success" if run.state == OperationRequest.State.SUCCEEDED else "failure")
    except PolicyError as refused:
        return {REFUSAL: str(refused)}


def apply_merged(merge: OperationRequest, then: dict[str, Any]) -> dict[str, str]:
    """Queue the run that applies the commit a merge made, once it landed."""

    if merge.state != OperationRequest.State.SUCCEEDED:
        return {}
    # GitHub is read again now, so the pull request reads merged before its apply ends.
    cadence.ask(reads=REPOSITORY_KINDS, subject=str(then.get("repository", "")))
    # GitHub's sha is the one value the approval did not fix.
    sha = _merge_commit(merge)
    if not _COMMIT.fullmatch(sha):
        raise PolicyError("GitHub reported no commit for the merge, so nothing was applied.")
    manifest, hosts = _approved_playbook(then)
    # The apply is its approver's while they may still run it.
    may_run(manifest, held_now(acting_for(merge)))
    bound = _run_input(manifest, sha, hosts, SEQUENCE.then(repository=str(then.get("repository", ""))))
    return {"run": str(queue_follow_up(manifest, bound, asked=merge, once=f"{manifest.id}:{sha}").pk)}


def _held(capability: str, offered_on: Callable[[Mapping[str, Any]], tuple[Container, ...]]) -> RefusedWhen:
    """Why a press of ``capability`` on what it names is held back now, as the
    update of a container ``offered_on`` gives it stands (``update_state``):
    None where no update offers that press, which the handler answers."""

    def held(named: Named, _asker: object) -> Refused | None:
        if not isinstance(named, Mapping):
            return None

        def offers(state: UpdateState | None) -> bool:
            press = state.action if state is not None else None
            return (
                press is not None
                and press.capability == capability
                and all(named.get(field) == value for field, value in press.target.items())
            )

        states = (update_state(item) for item in offered_on(named))
        return next((state.approval.held for state in states if offers(state) and state.approval.held), None)

    return held


def _approved_on(named: Mapping[str, Any]) -> tuple[Container, ...]:
    """The containers of every update the pull request ``named`` moves."""

    pull = (named.get("repository", ""), named.get("number", ""))
    return tuple(
        item
        for update in app_updates()
        if (update.repository, str(update.number)) == pull
        for item in update.containers
    )


def _applied_on(named: Mapping[str, Any]) -> tuple[Container, ...]:
    repository = named.get("repository", "")
    return merged_of(repository, named.get("app", "")) if repository in repositories() else ()


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            APPROVE,
            "Approve an app update: merge its pull request at the head you reviewed, then apply the merge where "
            "the app runs.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApproveUpdateCommand,
            approve_update,
            refused_when=_held(APPROVE, _approved_on),
            waits=every_call,
            approves=True,
            measured=_measured,
            shown=_shown,
            execution_notes=(
                "Refuse unless one adopted playbook applies app updates and you may run it.",
                "Refuse an update whose head moved, whose diff GitHub did not give, or whose checks are not passing.",
                "Refuse while an approval at that head merges or applies, or once it merged.",
                (
                    "Queue the merge at that head; once GitHub makes the merge commit, queue one run of the "
                    "playbook with the commit as its revision on the machines the app runs on. Each runs as you, "
                    "a step of the update."
                ),
                "An agent's call waits for an operator's approval.",
            ),
            label="Approve update",
            verb="Approve",
            wants="merge and apply an app update",
        ),
        CapabilitySpec(
            APPLY,
            "Apply the release an app's default branch pins where it runs something older.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApplyUpdateCommand,
            apply_update,
            refused_when=_held(APPLY, _applied_on),
            waits=every_call,
            execution_notes=(
                "Refuse unless one adopted playbook applies app updates and you may run it.",
                "Refuse an app whose containers each run what the default branch pins, or a head that moved.",
                "Refuse while a run of that head waits or works, or once one applied it, until the app is read again.",
                "Refuse where a container of the app runs on a machine the playbook does not run on.",
                "Queue one run of the playbook with the head as its revision, as you.",
                "An agent's call waits for an operator's approval.",
            ),
            label="Apply update",
            verb="Apply",
            wants="apply an app update",
        ),
    )


class _Refused(NamedTuple):
    """Why an update cannot be approved as it stands, "" where it can, the
    few words on the control of what clears it, whether it ends by itself
    (``Refused.settles``), and the run that shows why, where one does."""

    why: Sentence
    clears: str
    settles: bool
    run: ActionLink | None = None
    # Whether it waits on someone outside, so nothing about it is anyone's here now.
    waits: bool = False

    @property
    def held(self) -> Refused | None:
        return Refused(self.why, settles=self.settles) if self.why else None


_APPROVABLE = _Refused("", "", settles=False)


def _review(said: Sentence) -> _Refused:
    """Refused for what a person reads on GitHub before approving it there."""

    return _Refused(said, "Review it on GitHub", settles=False)


def _unapprovable(update: AppUpdate) -> _Refused:
    """Why ``update`` cannot be approved as it stands (``_Refused``)."""

    if not update.renovates:
        return _review(worded("HQ did not open it from this repository. Review it on GitHub."))
    if not update.onto_default:
        return _review(worded("It merges into a branch other than its default. Review it on GitHub."))
    if not update.whole:
        return _review(worded("HQ could not read every file it changes. Review it on GitHub."))
    if not update.within_apps:
        return _review(worded("It changes files outside the apps it updates. Review it on GitHub."))
    if not update.readable:
        return _review(
            worded("HQ could not read the images this update moves from its Compose files. Review it on GitHub.")
        )
    if (checks := update.checks.state if update.checks else "") == "pending":
        return _Refused(worded("Its checks are running. Approve it once they pass."), "Wait for its checks", True)
    if checks != "success":
        failed = update.checks_said.run
        # A refusal that waits on someone outside clears once a newer head passes, with nothing to open now.
        if (known := update.checks_said.refused) is not None and known.waits:
            return _Refused(known.waits, known.waits.removesuffix("."), True, waits=True)
        return _Refused(
            worded("Its checks are not passing. Approve it once they pass."),
            "Open its checks",
            False,
            opens("Open failing check", failed) if failed else None,
        )
    return _APPROVABLE


# Why GitHub refused a merge (``github.GitHubMergeRefusal``), as the update says it.
REFUSED = {
    "head_moved": ("Merge refused", "GitHub says the head moved after the approval"),
    "not_mergeable": ("Merge refused", "GitHub says it cannot merge it as it stands"),
    "checks_failing": ("Merge refused", "GitHub says its checks fail"),
    "checks_pending": ("Merge held", "Its checks have not all passed"),
    "not_installed": ("Merge refused", "HQ's GitHub App is not installed on its repository"),
    "not_default_branch": ("Merge refused", "GitHub says it merges into a branch other than its default"),
}


def waits_on(operation: OperationRequest) -> str:
    """What a queued step the controller takes waits for while it does not
    report, "" once it does; a playbook's run says what it waits on as it
    stands (``work_runs.standing_of``)."""

    if operation.state != OperationRequest.State.QUEUED or operation.action == OperationRequest.Action.RUN:
        return ""
    return controller_standing().cannot("")


# The readings the applier states of each machine it runs on, each record
# read through its model alone: what each app runs after the pull, stated
# once the machine's last pull is of the revision asked, and one record of
# that pull.
PULLED = "apps.pull"
RECEIPT = "apps.receipt"
RELEASED = "ok"


class AppRelease(BaseModel):
    """What the applier did with one service of an app
    (``compose_project_outcomes``): ``result`` one of ``_RESULTS``,
    ``changed`` whether it replaced what ran, ``image`` what runs after."""

    model_config = ConfigDict(frozen=True)

    project: str
    service: str = ""
    image: str = ""
    result: str
    health: str = ""
    changed: bool


class PullReceipt(BaseModel):
    """The machine's last pull, beside the revision a run asked for: the
    revision that pull attempted, and whether it was of the one asked and
    released every app."""

    model_config = ConfigDict(frozen=True)

    revision: str
    last_attempt: str
    ok: bool


def _read[Model: BaseModel](model: type[Model], record: Mapping[str, Any]) -> Model | None:
    try:
        return model.model_validate(record)
    except ValidationError:
        return None


# How the applier's result for an app is said: the words before the app and
# after it, and the tone a record of it is said in; one that released an app
# it did not change is said as left alone. Beside its app's name, the words
# close up without it.
_RESULTS = {
    RELEASED: ("Released", "", Tone.GOOD),
    "refused": ("Refused", "; its trial failed, so it runs as before", Tone.ATTENTION),
    "rolled_back": ("Rolled back", "", Tone.ATTENTION),
    "failed": ("Failed to release", "", Tone.SERIOUS),
}
_UNCHANGED = ("Left", " as it was", Tone.NEUTRAL)


def _pulled(record: Mapping[str, Any]) -> Stated:
    """What the applier did with one service: the app, and its service where
    that has a name of its own; what it did, the release it runs and the
    health it found; and the same as one clause of the run's result,
    "Released example-app 1.2, healthy"."""

    project, service = str(record.get("project") or ""), str(record.get("service") or "")
    title = str(dotted(project, service)) if service not in ("", project) else project
    release = _read(AppRelease, record)
    if release is None:
        unreadable = Unreadable("not an app release").words
        return Stated(title, unreadable, Tone.NEUTRAL, unreadable)
    unchanged = release.result == RELEASED and not release.changed
    before, after, tone = (
        _UNCHANGED if unchanged else _RESULTS.get(release.result, (f"{capfirst(release.result)}:", "", Tone.NEUTRAL))
    )
    image = ImageRef.parse(release.image)
    version = image.said if image else ""
    app = " ".join(filter(None, (release.project, service if service != release.project else "", version)))
    clause = f"{before} {app}{after}" if app else f"{before}{after}"
    return Stated(
        title,
        str(dotted(f"{before}{after}", version, release.health)),
        tone,
        f"{clause}, {release.health}" if release.health else clause,
    )


PULLED_KIND = StatedKind("App releases", _pulled)


def _receipt(record: Mapping[str, Any]) -> Stated:
    """The machine's last pull as it stands beside the revision asked: only
    one of that revision that released every app applied it. One that
    applied is said by what it released; its revision is the run's detail."""

    title = short_commit(record.get("revision"))
    receipt = _read(PullReceipt, record)
    if receipt is None:
        said, tone = Unreadable("not a pull receipt").words, Tone.NEUTRAL
    elif receipt.ok:
        return Stated(title, "Applied", Tone.GOOD, "")
    elif receipt.last_attempt == receipt.revision:
        said, tone = "Not every app released", Tone.SERIOUS
    else:
        # The pull diffs from the revision its last attempt proved, so with none it releases every app.
        said = (
            f"Last attempted {short_commit(receipt.last_attempt)}"
            if receipt.last_attempt
            else str(dotted(NoneHeld("pulls").words, "Releases every app"))
        )
        tone = Tone.NEUTRAL
    return Stated(title, said, tone, said)


RECEIPT_KIND = StatedKind("Pull", _receipt)


def pull_applied(stated: tuple[dict[str, Any], ...]) -> bool:
    """Whether a run's readings say every machine's pull applied the revision it asked."""

    receipts = [_read(PullReceipt, record) for each in stated if each["kind"] == RECEIPT for record in each["records"]]
    return bool(receipts) and all(receipt is not None and receipt.ok for receipt in receipts)


def applied_at(machine: str, app: str) -> str:
    """The revision ``machine`` last released ``app`` at: that of the newest
    run that succeeded there whose ``apps.pull`` reading has the app
    released, or "" where none has."""

    released = _pulls().released
    return released.get((normalized_hostname(machine), app), "")


class _Pulls(NamedTuple):
    """What the applier's runs said of each machine's apps: the revision each
    machine last released each app at, by the machine's name and the app,
    and the apps its newest pull there named, which are those it releases
    there; a refused pull names each of them too."""

    released: dict[tuple[str, str], str]
    apps: dict[str, frozenset[str]]


@projected
def _pulls() -> _Pulls:
    """Read once, since a page asks it of every app it draws."""

    runs = OperationRequest.objects.filter(
        action=OperationRequest.Action.RUN, result__stated__has_key="readings"
    ).order_by("-created_at")
    released: dict[tuple[str, str], str] = {}
    apps: dict[str, frozenset[str]] = {}
    for run in runs.only("input", "result", "state").iterator():
        revision = str(((run.input or {}).get("parameters") or {}).get(REVISION) or "")
        for host, readings in (run.result["stated"]["readings"] or {}).items():
            pulled = [release for each in (readings or {}).get(PULLED) or () if (release := _read(AppRelease, each))]
            if pulled:
                apps.setdefault(host, frozenset(release.project for release in pulled))
            if run.state != OperationRequest.State.SUCCEEDED:
                continue
            for release in pulled:
                if release.result == RELEASED:
                    released.setdefault((host, release.project), revision)
    return _Pulls(released, apps)


def approval_of(update: AppUpdate, row: WorkflowInstance | None = None) -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    return _approval(
        update.containers,
        _unapprovable(update),
        f"Merges {update.label} and applies its merge commit",
        row,
    )


def held_back(items: tuple[Container, ...]) -> Refused | None:
    """Why a change to ``items`` could not be applied now, as an approval of it
    would be held back (``_approval``); None where it could."""

    return _approval(items, _APPROVABLE, "", None).held


def apply_of(repository: str, head: str, items: tuple[Container, ...], row: WorkflowInstance | None = None) -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    return _approval(items, _APPROVABLE, f"Applies {repository} at {short_commit(head)}", row)


def _approval(items: tuple[Container, ...], refused: _Refused, does: str, row: WorkflowInstance | None) -> Approval:
    """Its press held back while no one playbook applies it, it is
    ``refused`` (why, and what clears it), that playbook does not run where
    ``items`` run, or its run's ``run_verdict`` refuses, where a run of the
    update's own (``row``) is never in its way."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(Refused(str(refusal), settles=False), clears="Adopt its playbook", adopt=True)
    if held := refused.held:
        return Approval(held, clears=refused.clears, run=refused.run, waits=refused.waits)
    try:
        hosts = applied_on(manifest, items)
        in_way = run_verdict(manifest, hosts, own=row.runs if row is not None else ())
    except ReleasedElsewhere as refusal:
        return Approval(Refused(str(refusal), settles=False), clears="Released by another playbook")
    except LoginRefused as refusal:
        return Approval(Refused(str(refusal), settles=False), clears="Authorize its run's login", login=True)
    except HostRefusal as refusal:
        return Approval(Refused(str(refusal), settles=False), clears="Check its playbook")
    if in_way is not None and (busy := held_words(in_way.details)) is not None:
        return Approval(Refused(busy.sentence, settles=True), clears=busy.waits, run=opens(busy.link, busy.href))
    interrupts = [f"{doing} {counted(len(names), 'name')}" for doing, names in interrupted(items)]
    said = ended(f"{does} on {get_text_list(list(hosts), 'and')}")
    return Approval(said=ended(f"{said} Interrupts {get_text_list(interrupts, 'and')}") if interrupts else said)
