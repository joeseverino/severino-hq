"""Approving an app update: one press previews the apply where the app runs,
merges the pull request at the head a person saw once the preview passes,
then applies the merge.

The preview and the apply are runs of the adopted playbook that fixes an
image update and takes the commit to apply as its ``revision``, the preview
in Ansible's check mode; the merge is the controller's
(``github.pull_request``'s ``merge``). Each step carries the next in its
input (``THEN``), queued once it ends (``resource_operations.follow``). What binds them
and what each may do: docs/Architecture.md, "Approving an app update".
"""

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, NamedTuple

from django.db import transaction
from django.utils.text import get_text_list
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.github import COMMIT, PULL_REQUEST_KIND, REPOSITORY
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND as OPEN_PULL_REQUEST, REPOSITORY_KINDS
lazy from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import own_operation

from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec, Named, refused_when
from .projection import read_once
from .record_errors import PolicyError, RecordNotFound, Sentence, worded
from .records.fields import RecordId
from .resource_operations import (
    ACTION_CAPABILITY,
    REFUSED as REFUSAL,
    THEN,
    OperationAsked,
    acting_for,
    queue_carried,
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
    merged_of,
    target_at_head,
    update_state,
)
lazy from .approval_review import ChangePreview
lazy from .approval_subjects import ApprovalSubject, every_call, measured_by, waits_for_a_person
lazy from .automation_logins import LOGIN_REFUSED
lazy from .automation_manifest import REVISION_INPUT as REVISION, OperationManifest
lazy from .automation_runs import (
    CHECK,
    may_run,
    operation_registry,
    queue_follow_up,
    queue_run,
    run_in_way,
)
lazy from .cadence import controller_standing
lazy from .capabilities import Consented, consent
lazy from .containers.findings import UPDATE
lazy from .containers.running import Container
lazy from .entity_links import web_url
lazy from .findings.model import opens
lazy from .github_estate import repositories
lazy from .images import ImageRef
lazy from .infrastructure import ManagedResourceCommand, save_carried, save_managed_resource, suggest_key
lazy from .labels import capfirst, dotted, short_commit
lazy from .machines import served_by
lazy from .payload_words import ChangeRow
lazy from .playbook_reach import logins_refused, reached
lazy from .security import held_now
lazy from .sequences import Flow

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

    pins = tuple(
        ChangeRow(
            label=f"{pin.get('app', '')} {pin.get('service', '')}".strip(),
            before=_release(pin.get("before")),
            after=_release(pin.get("after")),
            change="changed" if pin.get("before") else "added",
        )
        for pin in held.baseline.get("pins") or ()
    )
    # Its subject is the pull request, `owner/name#number`, whose files GitHub shows under its address.
    update = next((each for each in app_updates() if f"{each.repository}#{each.number}" == held.resource_key), None)
    interrupts = tuple(
        ChangeRow(label=f"Interrupts {doing}", before="", after=", ".join(names), change="")
        for doing, names in interrupted(update.containers if update else ())
    )
    pull = web_url(update.url) if update else ""
    return ChangePreview(
        label="Would change",
        rows=(*pins, *interrupts),
        lines=(),
        more_label=FILES if pull else "",
        more_url=f"{pull}/files" if pull else "",
    )


def _release(reference: Any) -> str:
    """A pin the consent holds whole, said as the release it names."""

    image = ImageRef.parse(reference)
    return image.said if image else ""


def _declared(spec: dict[str, Any], save: Callable[[ManagedResourceCommand, str | None], None]) -> ManagedResource:
    """The pull request's record, at the head approved, written by ``save``."""

    current = (
        ManagedResource.objects.select_for_update()
        .filter(kind=PULL_REQUEST_KIND, spec__repository=spec["repository"], spec__number=spec["number"])
        .first()
    )
    key = current.key if current else suggest_key(PULL_REQUEST_KIND, spec)
    save(ManagedResourceCommand(key=key, kind=PULL_REQUEST_KIND, spec=spec), key if current else None)
    return ManagedResource.objects.select_for_update().get(key=key)


def _parameters(manifest: OperationManifest, revision: str) -> dict[str, Any]:
    try:
        return manifest.input_type.model_validate({REVISION: revision}).model_dump(mode="json")
    except ValidationError as refused:
        raise PolicyError("The playbook refused the commit as its revision, so nothing ran.") from refused


def update_id(repository: str, app: str, target: str) -> str:
    """One update's identity: ``app`` of ``repository`` moved to ``target``,
    the image a pin names as written, or for an update that moves no pin the
    commit that brings it. It reads the same before the merge and after,
    whoever merged it, and an unrelated commit leaves it alone, so the card
    finds every operation of the update by it, the key each is filed under
    (``sequences.SequenceSpec.flow``)."""

    digest = hashlib.sha256("\n".join((repository.casefold(), app, target)).encode()).hexdigest()[:12]
    return f"{app}@{digest}"


def updates_of(repository: str, targets: list[list[str]], commit: str) -> Flow:
    """What every operation of a change is filed as: a step of each update it
    makes, by its identity, where a target of "" is the commit ``commit``."""

    return SEQUENCE.flow(*sorted({update_id(repository, app, target or commit) for app, target in targets}))


@transaction.atomic
def approve_update(command: ApproveUpdateCommand, *, consented: Consented) -> OperationAsked:
    """Preview the apply of the update at the head reviewed where it runs,
    carrying the merge to queue once the preview passes, and the run that
    applies the merge once it is made."""

    manifest = _applier_for(consented)
    updates = _updates(command)
    if not updates:
        raise RecordNotFound("No open app update is that pull request.")
    if updates[0].head != command.head_sha:
        raise PolicyError("The update has a new head commit since you reviewed it. Review it again.")

    def save(declared: ManagedResourceCommand, current_key: str | None) -> None:
        save_managed_resource(declared, consented=consented, current_key=current_key)

    flow, then = _previewed(manifest, updates, command.head_sha, save)
    # The preview is the run in check mode, asked the one way every preview
    # is (``queue_run``), whose record is the playbook's as approved: the
    # apply runs only while it still is.
    return _queue_apply(manifest, _moved(updates), command.head_sha, then, consented=consented, flow=flow, check=True)


def _previewed(
    manifest: OperationManifest,
    updates: tuple[AppUpdate, ...],
    head: str,
    save: Callable[[ManagedResourceCommand, str | None], None],
) -> tuple[Flow, Callable[[tuple[str, ...]], dict[str, Any]]]:
    """What a preview of ``updates`` at ``head`` is filed as, and what it
    carries on the machines it runs on: the pull request's record at that
    head, written by ``save``, then its merge and the apply after it."""

    repository, number = updates[0].repository, updates[0].number
    # An update that moves no pin is brought by a commit: the head until the merge, then the commit it makes.
    targets = [[update.app, target] for update in updates for target in update.targets or ("",)]

    def then(hosts: tuple[str, ...]) -> dict[str, Any]:
        pull = _declared({"repository": repository, "number": number, "head_sha": head}, save)
        applies = SEQUENCE.then(**_bound(manifest, hosts), repository=repository, targets=targets)
        apps = sorted({update.app for update in updates})
        return SEQUENCE.then(pull_request=pull.key, head_sha=head, apps=apps, **{THEN: applies})

    return updates_of(repository, targets, head), then


def preview_fix(asked: OperationRequest, head: str, carried: Mapping[str, Any]) -> OperationRequest | None:
    """Preview the fix HQ proposed (``app_update_open``) at ``head``, the
    commit HQ made, as the approval of the press ``asked`` is, once for that
    press and head: as its requester, on the machines and with the playbook
    the press fixed (``carried``). None while its checks run; refused once
    they fail, which ends the press, and where anything else would refuse an
    approval or its requester may no longer run the playbook."""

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
    acting = acting_for(asked)
    may_run(manifest, held_now(acting))

    def save(declared: ManagedResourceCommand, current_key: str | None) -> None:
        save_carried(declared, principal=acting, current_key=current_key)

    with own_operation(asked, operation=APPROVE, principal=acting):
        flow, then = _previewed(manifest, updates, head, save)
        bound = {**_run_input(manifest, head, hosts, then(hosts)), CHECK: True}
    return queue_follow_up(manifest, bound, asked=asked, once=f"fix:{asked.pk}:{head}", flow=flow)


def _approved_playbook(then: Mapping[str, Any]) -> tuple[OperationManifest, tuple[str, ...]]:
    """The playbook a step carries, refused unless it is still at the revision
    approved, and the machines it runs on, refused where it may not reach them."""

    manifest = operation_registry().get(str(then.get("operation", "")))
    if manifest is None or manifest.revision != then.get("revision"):
        raise PolicyError("The playbook changed after it was approved, so nothing ran.")
    hosts = tuple(str(host) for host in then.get("hosts") or ())
    reached(manifest, hosts)
    return manifest, hosts


def _applier_for(consented: Consented) -> OperationManifest:
    """The playbook that applies an app update (``applier``), refused unless the person who consented may run it."""

    manifest = applier()
    may_run(manifest, consent(consented).principal)
    return manifest


def applies_on(items: tuple[Container, ...], *, consented: Consented) -> dict[str, Any]:
    """The playbook that would apply a change to ``items`` and the machines it
    runs on, as a press fixes them for the steps after it (``preview_fix``),
    refused as an approval of it would be."""

    manifest = _applier_for(consented)
    hosts = applied_on(manifest, items)
    reached(manifest, hosts)
    return _bound(manifest, hosts)


def _queue_apply(
    manifest: OperationManifest,
    items: tuple[Container, ...],
    revision: str,
    then: Callable[[tuple[str, ...]], dict[str, Any]],
    *,
    consented: Consented,
    flow: Flow,
    check: bool = False,
) -> OperationAsked:
    """Queue ``manifest``'s run at ``revision`` on the machines ``items`` run
    on, carrying what ``then`` makes of them; while HQ moves the update
    already, where that stands, queuing nothing (``again``)."""

    if (repeated := _at_work(items)) is not None:
        return repeated
    hosts = applied_on(manifest, items)
    reached(manifest, hosts)
    bound = _run_input(manifest, revision, hosts, then(hosts))
    return queue_run(manifest, bound, reason="", consented=consented, check=check, flows=(flow,))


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
    releases = read_once("app_update_approval.pulls", _pulls).apps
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
    flow = updates_of(command.repository, [[command.app, target_at_head(item)] for item in items], command.head_sha)
    then = SEQUENCE.then(repository=command.repository)
    return _queue_apply(manifest, items, command.head_sha, lambda _hosts: then, consented=consented, flow=flow)


def run_ended(run: OperationRequest, then: dict[str, Any]) -> dict[str, Any]:
    """What follows a run of the applier once it ended: a passed preview's
    merge, and after an apply, however it ended, a read of the containers it
    may have moved, so its health check says now what it left them as."""

    # Only a preview carries a merge: a run that acted merges nothing.
    if (run.input or {}).get(CHECK) is True:
        return _merge_previewed(run, then) if run.state == OperationRequest.State.SUCCEEDED else {}
    cadence.ask(reads=CONTAINER_CHANGED)
    # Its own savepoint, so a refused deployment keeps the read and says itself as ``follow`` does.
    try:
        with transaction.atomic():
            return deployments.asked(run, "success" if run.state == OperationRequest.State.SUCCEEDED else "failure")
    except PolicyError as refused:
        return {REFUSAL: str(refused)}


def _merge_previewed(preview: OperationRequest, then: dict[str, Any]) -> dict[str, str]:
    """Queue the merge a preview carries, now that it passed."""

    pull = (
        ManagedResource.objects.select_for_update()
        .filter(kind=PULL_REQUEST_KIND, key=str(then.get("pull_request", "")))
        .first()
    )
    if pull is None or pull.spec.get("head_sha") != then.get("head_sha"):
        raise PolicyError("The pull request was approved at another head since, so nothing merged.")
    # The merge is its approver's while they may still run what applies it.
    manifest = operation_registry().get(str((then.get(THEN) or {}).get("operation", "")))
    if manifest is None:
        raise PolicyError("The playbook changed after it was approved, so nothing merged.")
    may_run(manifest, held_now(acting_for(preview)))
    # The merge is a step of each update its preview is.
    filed = SEQUENCE.flow(*preview.flows.filter(sequence=SEQUENCE.name).values_list("key", flat=True))
    # Keyed on the preview, so a merge GitHub refused is asked again by the next approval at the same head.
    merge = queue_carried(
        pull,
        OperationRequest.Action.MERGE,
        asked=preview,
        once=f"merge:{pull.pk}:{pull.spec['head_sha']}:{preview.pk}",
        carries={"head_sha": pull.spec["head_sha"], "apps": then.get("apps"), THEN: then.get(THEN)},
        flow=filed,
    )
    return {"merge": str(merge.pk)}


def apply_merged(merge: OperationRequest, then: dict[str, Any]) -> dict[str, str]:
    """Queue the run that applies the commit a merge made, once it landed."""

    if merge.state != OperationRequest.State.SUCCEEDED:
        return {}
    # GitHub is read again now, so the pull request reads merged before its apply ends.
    cadence.ask(reads=REPOSITORY_KINDS, subject=str(then.get("repository", "")))
    # GitHub's sha is the one value the approval did not fix.
    sha = str(((merge.result or {}).get("status") or {}).get("merge_sha") or "")
    if not _COMMIT.fullmatch(sha):
        raise PolicyError("GitHub reported no commit for the merge, so nothing was applied.")
    manifest, hosts = _approved_playbook(then)
    bound = _run_input(manifest, sha, hosts, SEQUENCE.then(repository=str(then.get("repository", ""))))
    filed = updates_of(str(then.get("repository", "")), list(then.get("targets") or ()), sha)
    return {"run": str(queue_follow_up(manifest, bound, asked=merge, once=f"{manifest.id}:{sha}", flow=filed).pk)}


def _held(capability: str, offered_on: Callable[[Mapping[str, Any]], tuple[Container, ...]]) -> Callable[[Named], str]:
    """Why a press of ``capability`` on what it names is held back now, as the
    update of a container ``offered_on`` gives it stands (``update_state``):
    "" where no update offers that press, which the handler answers."""

    def held(named: Named) -> str:
        if not isinstance(named, Mapping):
            return ""

        def offers(state: UpdateState | None) -> bool:
            press = state.action if state is not None else None
            return (
                press is not None
                and press.capability == capability
                and all(named.get(field) == value for field, value in press.target.items())
            )

        states = (update_state(item) for item in offered_on(named))
        return next((state.approval.held for state in states if offers(state) and state.approval.held), "")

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
    handler = refused_when(_held(APPROVE, _approved_on))(
        waits_for_a_person(every_call)(measured_by(_measured, shown=_shown)(approve_update))
    )
    return (
        CapabilitySpec(
            APPROVE,
            "Approve an app update: preview applying it where the app runs, then merge its pull request at the "
            "head you reviewed and apply the merge.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApproveUpdateCommand,
            handler,
            execution_notes=(
                "Refuse unless one adopted playbook applies app updates and you may run it.",
                "Refuse an update whose head moved, whose diff GitHub did not give, or whose checks are not passing.",
                "Refuse while an approval at that head previews, merges or applies, or once it merged.",
                (
                    "Queue a preview of that playbook at the head, in check mode, on the machines the app runs on. "
                    "Once it passes, "
                    "queue the merge at that head; once GitHub makes the merge commit, queue one run of the "
                    "playbook with the commit as its revision. Each runs as you, a step of the update."
                ),
                "A preview that fails merges nothing, and the update says which step it stopped on.",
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
            refused_when(_held(APPLY, _applied_on))(waits_for_a_person(every_call)(apply_update)),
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
    """Why an update cannot be approved as it stands, the few words on the
    control of what clears it, both "" where it can, and the run that shows
    why, where one does."""

    why: Sentence
    clears: str
    run: ActionLink | None = None


def _unapprovable(update: AppUpdate) -> _Refused:
    """Why ``update`` cannot be approved as it stands (``_Refused``)."""

    review = "Review it on GitHub"
    if not update.renovates:
        return _Refused(worded("HQ did not open it from this repository. Review it on GitHub."), review)
    if not update.onto_default:
        return _Refused(worded("It merges into a branch other than its default. Review it on GitHub."), review)
    if not update.whole:
        return _Refused(worded("HQ could not read every file it changes. Review it on GitHub."), review)
    if not update.within_apps:
        return _Refused(worded("It changes files outside the apps it updates. Review it on GitHub."), review)
    if not update.readable:
        return _Refused(
            worded("HQ could not read the images this update moves from its Compose files. Review it on GitHub."),
            review,
        )
    if (checks := update.checks.state if update.checks else "") == "pending":
        return _Refused(worded("Its checks are running. Approve it once they pass."), "Wait for its checks")
    if checks != "success":
        failed = update.checks_said.run
        return _Refused(
            worded("Its checks are not passing. Approve it once they pass."),
            "Open its checks",
            opens("Open failing check", failed) if failed else None,
        )
    return _Refused("", "")


# Why GitHub refused a merge (``github.MergeRefusal``), as the update says it.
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
# that pull, stated by a preview too.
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

    released = read_once("app_update_approval.pulls", _pulls).released
    return released.get((normalized_hostname(machine), app), "")


class _Pulls(NamedTuple):
    """What the applier's runs said of each machine's apps: the revision each
    machine last released each app at, by the machine's name and the app,
    and the apps its newest pull there named, which are those it releases
    there; a refused pull names each of them too."""

    released: dict[tuple[str, str], str]
    apps: dict[str, frozenset[str]]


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


def approval_of(update: AppUpdate, identity: str = "") -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    return _approval(
        update.containers,
        _unapprovable(update),
        f"Merges {update.label} and applies its merge commit",
        identity,
    )


def held_back(items: tuple[Container, ...]) -> str:
    """Why a change to ``items`` could not be applied now, as an approval of it
    would be held back (``_approval``); "" where it could."""

    return _approval(items, _Refused("", ""), "", "").held


def apply_of(repository: str, head: str, items: tuple[Container, ...], identity: str = "") -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    return _approval(items, _Refused("", ""), f"Applies {repository} at {short_commit(head)}", identity)


def _approval(items: tuple[Container, ...], refused: _Refused, does: str, identity: str) -> Approval:
    """Its press held back while no one playbook applies it, it is
    ``refused`` (why, and what clears it), that playbook does not run where
    ``items`` run, or a run other than the update's own (``identity``,
    ``update_id``) is in its way."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(str(refusal), clears="Adopt its playbook", adopt=True)
    if refused.why:
        return Approval(refused.why, clears=refused.clears, run=refused.run)
    try:
        hosts = applied_on(manifest, items)
    except ReleasedElsewhere as refusal:
        return Approval(str(refusal), clears="Released by another playbook")
    except PolicyError as refusal:
        return Approval(str(refusal), clears="Check where its playbook runs")
    # A machine that refused the login the run plays as refuses the press, as ``reached`` does.
    if logins_refused(manifest, hosts):
        return Approval(LOGIN_REFUSED, clears="Authorize its run's login", login=True)
    # A press while another run holds the playbook or its machines is refused (``queue_run``).
    if (busy := run_in_way(manifest, hosts, SEQUENCE.filed().get(identity, ()))) is not None:
        return Approval(busy.sentence, clears=busy.waits, run=opens(busy.link, busy.href))
    interrupts = [f"{doing} {counted(len(names), 'name')}" for doing, names in interrupted(items)]
    said = ended(f"{does} on {get_text_list(list(hosts), 'and')}")
    return Approval(said=ended(f"{said} Interrupts {get_text_list(interrupts, 'and')}") if interrupts else said)
