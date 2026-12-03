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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final

from django.db import transaction
from django.utils.text import capfirst, get_text_list
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.github import COMMIT, PULL_REQUEST_KIND, REPOSITORY
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND

from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound, Sentence, worded
from .records.fields import RecordId
from .resource_operations import ACTION_CAPABILITY, REFUSED as REFUSAL, THEN, OperationAsked, queue_carried
from .run_readings import StatedKind
from .security import Capability, PolicyDenied
from .tone import Tone
from .ui import counted, ended
lazy from . import app_update_deployments as deployments, cadence
lazy from .absence import NoneHeld, Unreadable
lazy from .app_update_flow import UPDATE as SEQUENCE, again
lazy from .app_updates import AppUpdate, app_updates, merged_of, target_at_head, update_state
lazy from .approval_review import ChangePreview
lazy from .approval_subjects import ApprovalSubject, every_call, measured_by, waits_for_a_person
lazy from .automation_logins import LOGIN_REFUSED
lazy from .automation_manifest import REVISION_INPUT as REVISION, OperationManifest
lazy from .automation_runs import (
    CHECK,
    capability_name,
    operation_registry,
    queue_follow_up,
    queue_run,
    run_in_way,
)
lazy from .cadence import controller_standing
lazy from .capabilities import Consented, command_spec, consent
lazy from .capability_policy import Rule, decide
lazy from .containers.findings import UPDATE
lazy from .containers.running import Container
lazy from .entity_links import web_url
lazy from .github_estate import repositories
lazy from .images import ImageRef
lazy from .infrastructure import ManagedResourceCommand, save_managed_resource, suggest_key
lazy from .labels import dotted
lazy from .machines import served_by
lazy from .payload_words import ChangeRow
lazy from .playbook_reach import logins_refused, reached
lazy from .sequences import Flow

_COMMIT = re.compile(COMMIT)
_ACTIVE = (OperationRequest.State.QUEUED, OperationRequest.State.CLAIMED)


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
        raise PolicyError(f"No adopted playbook applies an app update. On {PLAYBOOKS}, adopt the one that does.")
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


def _image(image: Any) -> str:
    return f"{image.name}:{image.tag}@{image.digest}" if image else ""


def _measured(command: ApproveUpdateCommand, _target: object = None) -> ApprovalSubject | None:
    """What an approval is of: the head, every pin before and after, what the
    new pins fix and bring, and the run that applies the merge, so a moved
    head, a changed pin or a new adoption stales it."""

    updates = _updates(command)
    if not updates:
        return None
    try:
        manifest = applier()
        hosts = applied_on(manifest, tuple(item for update in updates for item in update.containers))
    except PolicyError:
        then = None
    else:
        then = {"operation": manifest.id, "revision": manifest.revision, "hosts": list(hosts)}
    return ApprovalSubject(
        PULL_REQUEST_KIND,
        f"{command.repository}#{command.number}",
        {
            "head": updates[0].head,
            "pins": [
                {
                    "app": update.app,
                    "service": pin.service,
                    "before": _image(pin.before),
                    "after": _image(pin.after),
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


def _may_run(manifest: OperationManifest, principal: Any) -> None:
    """Refuse a principal the playbook's own run command would refuse: its
    authority, and an agent's rule that keeps it off that command."""

    spec = command_spec(capability_name(manifest.id))
    spec.authorize(principal)
    if decide(spec, principal, None, None).rule == Rule.DENY:
        raise PolicyDenied(f"{spec.name} is refused for {principal.actor}, so approving the update is too.")


def _declared(command: ApproveUpdateCommand, *, consented: Consented) -> ManagedResource:
    """The pull request's record, at the head approved."""

    spec = {"repository": command.repository, "number": command.number, "head_sha": command.head_sha}
    current = (
        ManagedResource.objects.select_for_update()
        .filter(kind=PULL_REQUEST_KIND, spec__repository=command.repository, spec__number=command.number)
        .first()
    )
    key = current.key if current else suggest_key(PULL_REQUEST_KIND, spec)
    save_managed_resource(
        ManagedResourceCommand(key=key, kind=PULL_REQUEST_KIND, spec=spec),
        consented=consented,
        current_key=key if current else None,
    )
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

    principal = consent(consented).principal
    manifest = applier()
    _may_run(manifest, principal)
    updates = _updates(command)
    if not updates:
        raise RecordNotFound("No open app update is that pull request.")
    if updates[0].head != command.head_sha:
        raise PolicyError("The update has a new head commit since you reviewed it. Review it again.")
    for update in updates:
        reason = _unapprovable(update)
        if reason:
            raise PolicyError(reason)
    if updates[0].containers and (repeated := again(update_state(updates[0].containers[0]))) is not None:
        return repeated
    hosts = applied_on(manifest, tuple(item for update in updates for item in update.containers))
    reached(manifest, hosts)
    pull = _declared(command, consented=consented)
    # An update that moves no pin is brought by a commit: the head until the merge, then the commit it makes.
    targets = [[update.app, target] for update in updates for target in update.targets or ("",)]
    # The preview is the run in check mode, asked the one way every preview
    # is (``queue_run``), whose record is the playbook's as approved: the
    # apply runs only while it still is.
    return queue_run(
        manifest,
        {
            "operation": manifest.id,
            "revision": manifest.revision,
            "parameters": _parameters(manifest, command.head_sha),
            "hosts": list(hosts),
            THEN: SEQUENCE.then(
                pull_request=pull.key,
                head_sha=command.head_sha,
                apps=sorted({update.app for update in updates}),
                **{
                    THEN: SEQUENCE.then(
                        operation=manifest.id,
                        revision=manifest.revision,
                        hosts=list(hosts),
                        repository=command.repository,
                        targets=targets,
                    )
                },
            ),
        },
        reason="",
        consented=consented,
        check=True,
        flow=updates_of(command.repository, targets, command.head_sha),
    )


def applied_on(manifest: OperationManifest, items: tuple[Container, ...]) -> tuple[str, ...]:
    """The machines an update of ``items`` applies on: each one they run on,
    refused where the playbook may not run. The playbook releases every app
    of the machine it runs on and refuses a commit that moves an app the
    machine does not run, so it never runs anywhere else."""

    hosts = tuple(sorted({normalized_hostname(item.machine.name) for item in items}))
    if not hosts:
        raise PolicyError("HQ reads no container of the app, so it has no machine to apply it on.")
    if not all(manifest.admits(MACHINE_KIND, host) for host in hosts):
        raise PolicyError("The playbook that applies it does not run on every machine the app runs on.")
    return hosts


# The repository that holds an app's Compose files, and the app, as an
# update to apply or to open names them.
type Holder = Annotated[
    str, Field(pattern=REPOSITORY, max_length=140), Describe("The repository that holds it, as owner/name.")
]
type App = Annotated[
    str,
    Field(pattern=r"^[A-Za-z0-9_.-]+$", max_length=100),
    Describe("The app, as its directory of Compose files names it."),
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

    principal = consent(consented).principal
    manifest = applier()
    _may_run(manifest, principal)
    items = merged_of(command.repository, command.app)
    if not items:
        raise RecordNotFound("Every container of that app runs what its default branch pins.")
    if (repositories()[command.repository].head or {}).get("sha") != command.head_sha:
        raise PolicyError("Its default branch has a new head since you looked. Look again.")
    if (repeated := again(update_state(items[0]))) is not None:
        return repeated
    hosts = applied_on(manifest, items)
    reached(manifest, hosts)
    return queue_run(
        manifest,
        {
            "operation": manifest.id,
            "revision": manifest.revision,
            "parameters": _parameters(manifest, command.head_sha),
            "hosts": list(hosts),
            THEN: SEQUENCE.then(repository=command.repository),
        },
        reason="",
        consented=consented,
        flow=updates_of(command.repository, [[command.app, target_at_head(item)] for item in items], command.head_sha),
    )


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
    # GitHub's sha is the one value the approval did not fix.
    sha = str(((merge.result or {}).get("status") or {}).get("merge_sha") or "")
    if not _COMMIT.fullmatch(sha):
        raise PolicyError("GitHub reported no commit for the merge, so nothing was applied.")
    manifest = operation_registry().get(str(then.get("operation", "")))
    if manifest is None or manifest.revision != then.get("revision"):
        raise PolicyError("The playbook adopted now is not the one approved, so nothing ran.")
    hosts = [str(host) for host in then.get("hosts") or ()]
    reached(manifest, tuple(hosts))
    bound = {
        "operation": manifest.id,
        "revision": manifest.revision,
        "parameters": _parameters(manifest, sha),
        "hosts": hosts,
        THEN: SEQUENCE.then(repository=str(then.get("repository", ""))),
    }
    filed = updates_of(str(then.get("repository", "")), list(then.get("targets") or ()), sha)
    return {"run": str(queue_follow_up(manifest, bound, asked=merge, once=f"{manifest.id}:{sha}", flow=filed).pk)}


def capabilities() -> tuple[CapabilitySpec, ...]:
    handler = waits_for_a_person(every_call)(measured_by(_measured, shown=_shown)(approve_update))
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
                "When an agent asks, it waits for an operator's approval.",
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
            waits_for_a_person(every_call)(apply_update),
            execution_notes=(
                "Refuse unless one adopted playbook applies app updates and you may run it.",
                "Refuse an app whose containers each run what the default branch pins, or a head that moved.",
                "Refuse while a run of that head waits or works, or once one applied it, until the app is read again.",
                "Refuse where a container of the app runs on a machine the playbook does not run on.",
                "Queue one run of the playbook with the head as its revision, as you.",
                "When an agent asks, it waits for an operator's approval.",
            ),
            label="Apply update",
            verb="Apply",
            wants="apply an app update",
        ),
    )


def _unapprovable(update: AppUpdate) -> Sentence:
    """Why ``update`` cannot be approved as it stands, or ""."""

    if not update.renovates:
        return worded("HQ's Renovate run did not open it from this repository. Review it on GitHub.")
    if not update.whole:
        return worded("HQ could not read every file it changes. Review it on GitHub.")
    if not update.within_apps:
        return worded("It changes files outside the apps it names. Review it on GitHub.")
    if not update.readable:
        return worded("HQ could not read the images this update moves from its Compose files. Review it on GitHub.")
    if (checks := update.checks.state if update.checks else "") == "pending":
        return worded("Its checks are running. Approve it once they pass.")
    if checks != "success":
        return worded("Its checks are not passing. Approve it once they pass.")
    return worded("")


# Why GitHub refused a merge (``github.MergeRefusal``), as the update says it.
REFUSED = {
    "head_moved": ("Merge refused", "GitHub's answer: the head moved after the approval"),
    "not_mergeable": ("Merge refused", "GitHub's answer: it cannot merge it as it stands"),
    "checks_failing": ("Merge refused", "GitHub's answer: its checks fail"),
    "checks_pending": ("Merge held", "Its checks have not all passed"),
    "not_installed": ("Merge refused", "HQ's GitHub App is not installed on its repository"),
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
    # The files of the machine's own half a merge since its last host run
    # changed, which the pull never installs, and the one command that
    # does, as the machine words it; empty while it runs what its head holds.
    host_changed: tuple[str, ...] = ()
    host_run: str = ""

    @property
    def host_said(self) -> str:
        """What only a host run installs and the command that runs it, "" where nothing waits on one."""

        if not self.host_changed:
            return ""
        return dotted(f"Only a host run installs {get_text_list(list(self.host_changed), 'and')}", self.host_run)


def _read[Model: BaseModel](model: type[Model], record: Mapping[str, Any]) -> Model | None:
    try:
        return model.model_validate(record)
    except ValidationError:
        return None


# Each result as a clause of a run's result, the app in place of ``{}``, and
# the tone a record of it is said in; one that released an app it did not
# change is said as left alone. Beside its app's name, the clause less the app.
_RESULTS = {
    RELEASED: ("Released {}", Tone.GOOD),
    "refused": ("Refused {}; its trial failed, so it runs as before", Tone.ATTENTION),
    "rolled_back": ("Rolled back {}", Tone.ATTENTION),
    "failed": ("Failed to release {}", Tone.SERIOUS),
}
UNCHANGED = ("Left {} as it was", Tone.NEUTRAL)


def _result(result: str, *, changed: bool = True) -> tuple[str, Tone]:
    if result == RELEASED and not changed:
        return UNCHANGED
    return _RESULTS.get(result, (f"{capfirst(result)}: {{}}", Tone.NEUTRAL))


def _released(record: Mapping[str, Any], app: str = "") -> tuple[str, Tone]:
    """What the applier did with one app, said of ``app`` (none: beside its
    name), and its tone, or why a record not of its shape says nothing."""

    release = _read(AppRelease, record)
    if release is None:
        return Unreadable("not an app release").words, Tone.NEUTRAL
    clause, tone = _result(release.result, changed=release.changed)
    return (clause.format(app) if app else clause.replace(" {}", "").removesuffix(": {}")), tone


def _version(release: AppRelease) -> str:
    image = ImageRef.parse(release.image)
    return image.said if image else ""


def _pulled(record: Mapping[str, Any]) -> str:
    """What the applier did with one service, the release it runs and the health it found."""

    release = _read(AppRelease, record)
    if release is None:
        return _released(record)[0]
    return dotted(_released(record)[0], _version(release), release.health)


def _pulled_said(record: Mapping[str, Any]) -> str:
    """The same as one clause of the run's result: "Released example-app 1.2, healthy"."""

    release = _read(AppRelease, record)
    if release is None:
        return _released(record)[0]
    service = release.service if release.service != release.project else ""
    said = _released(record, " ".join(filter(None, (release.project, service, _version(release)))))[0]
    return f"{said}, {release.health}" if release.health else said


def _release_title(record: Mapping[str, Any]) -> str:
    """The app, and its service where the service has a name of its own."""

    project, service = str(record.get("project") or ""), str(record.get("service") or "")
    return dotted(project, service) if service not in ("", project) else project


PULLED_KIND = StatedKind(
    "App releases",
    title=_release_title,
    describe=_pulled,
    tone=lambda record: _released(record)[1],
    said=_pulled_said,
)


def _receipt_said(record: Mapping[str, Any]) -> tuple[str, Tone]:
    """The machine's last pull as it stands beside the revision asked: only
    one of that revision that released every app applied it."""

    receipt = _read(PullReceipt, record)
    if receipt is None:
        return Unreadable("not a pull receipt").words, Tone.NEUTRAL
    if receipt.host_said:
        return receipt.host_said, Tone.ATTENTION
    if receipt.ok:
        return "Applied", Tone.GOOD
    if receipt.last_attempt == receipt.revision:
        return "Not every app released", Tone.SERIOUS
    # The pull diffs from the revision its last attempt proved, so with none it releases every app.
    return (
        f"Last attempted {receipt.last_attempt[:12]}"
        if receipt.last_attempt
        else dotted(NoneHeld("pulls").words, "Releases every app")
    ), Tone.NEUTRAL


RECEIPT_KIND = StatedKind(
    "Pull",
    title=lambda record: str(record.get("revision") or "")[:12],
    describe=lambda record: _receipt_said(record)[0],
    tone=lambda record: _receipt_said(record)[1],
    # A pull that applied is said by what it released; its revision is the run's detail.
    said=lambda record: "" if _receipt_said(record)[1] == Tone.GOOD else _receipt_said(record)[0],
)


def host_runs(stated: tuple[dict[str, Any], ...]) -> str:
    """What only a host run installs on each machine a run's readings name, and how, "" where none waits on one."""

    receipts = (
        (each["host"], _read(PullReceipt, record))
        for each in stated
        if each["kind"] == RECEIPT
        for record in each["records"]
    )
    return dotted(*(f"{host}: {receipt.host_said}" for host, receipt in receipts if receipt and receipt.host_said))


def pull_applied(stated: tuple[dict[str, Any], ...]) -> bool:
    """Whether a run's readings say every machine's pull applied the revision it asked."""

    receipts = [_read(PullReceipt, record) for each in stated if each["kind"] == RECEIPT for record in each["records"]]
    return bool(receipts) and all(receipt is not None and receipt.ok for receipt in receipts)


def applied_at(machine: str, app: str) -> str:
    """The revision ``machine`` last released ``app`` at: that of the newest
    run that succeeded there whose ``apps.pull`` reading has the app
    released, or "" where none has."""

    host = normalized_hostname(machine)
    runs = OperationRequest.objects.filter(
        action=OperationRequest.Action.RUN,
        state=OperationRequest.State.SUCCEEDED,
        **{f"result__stated__readings__{host}__has_key": PULLED},
    ).order_by("-created_at")
    for run in runs.only("input", "result").iterator():
        pulled = (_read(AppRelease, each) for each in run.result["stated"]["readings"][host][PULLED] or ())
        if any(each is not None and (each.project, each.result) == (app, RELEASED) for each in pulled):
            return str(((run.input or {}).get("parameters") or {}).get(REVISION) or "")
    return ""


def apply_target(managed: Any, head: str) -> dict[str, str]:
    """The route arguments a press applying ``managed``'s app at ``head`` posts to."""

    owner, _, name = managed.repository.partition("/")
    return {"owner": owner, "name": name, "app": managed.app, "head_sha": head}


def approve_target(update: AppUpdate) -> dict[str, str]:
    """The route arguments a press approving ``update`` at its head posts to."""

    owner, _, name = update.repository.partition("/")
    return {"owner": owner, "name": name, "number": str(update.number), "head_sha": update.head}


@dataclass(frozen=True, slots=True)
class Approval:
    """Where approving an update stands, as its page, its finding and its
    record each show it: why no approval is offered (``held``, "" when one
    is), and what the press does when it is."""

    held: str = ""
    said: str = ""
    # Held because no one adopted playbook applies it: the Playbooks page's step.
    adopt: bool = False
    # Held because a machine it runs on refuses the login its run plays as:
    # that machine's finding's step.
    login: bool = False


def approval_of(update: AppUpdate) -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    return _approval(
        update.containers,
        _unapprovable(update),
        f"Merges {update.label} and applies its merge commit",
    )


def apply_of(repository: str, head: str, items: tuple[Container, ...]) -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(str(refusal), adopt=True)
    del manifest
    return _approval(items, "", f"Applies {repository} at {head[:7]}")


def _approval(items: tuple[Container, ...], refused: str, does: str) -> Approval:
    """Its press held back while no one playbook applies it, it is
    ``refused``, or that playbook does not run where ``items`` run."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(str(refusal), adopt=True)
    if refused:
        return Approval(refused)
    try:
        hosts = applied_on(manifest, items)
    except PolicyError as refusal:
        return Approval(str(refusal))
    # A machine that refused the login the run plays as refuses the press, as ``reached`` does.
    if logins_refused(manifest, hosts):
        return Approval(LOGIN_REFUSED, login=True)
    # A press while another run holds the playbook or its machines is refused (``queue_run``).
    if busy := run_in_way(manifest, hosts):
        return Approval(busy)
    interrupts = [f"{doing} {counted(len(names), 'name')}" for doing, names in interrupted(items)]
    said = ended(f"{does} on {get_text_list(list(hosts), 'and')}")
    return Approval(said=ended(f"{said} Interrupts {get_text_list(interrupts, 'and')}") if interrupts else said)
