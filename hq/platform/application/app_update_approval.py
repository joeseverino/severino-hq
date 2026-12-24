"""Approving an app update: one press merges the pull request at the head a
person saw, then applies the merge where the app runs.

The merge is the controller's (``github.pull_request``'s ``merge``); the
apply is a run of the adopted playbook that fixes an image update and takes
the commit to apply as its ``revision``. The merge hands the apply on
(``instance_rows.handed``), queued once it ends (``resource_operations.follow``). What
binds them and what each may do: docs/Architecture.md, "Approving an app update".
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import Annotated, Any, Final

from django.db import transaction
from django.db.models import Q
from django.utils.text import get_text_list
from pydantic import Field, ValidationError

from hq.domains.control_plane.models import ManagedResource, OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_adapters.github import COMMIT, PULL_REQUEST_KIND, REPOSITORY
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.github import (
    HISTORY_KEPT,
    PULL_REQUEST_KIND as OPEN_PULL_REQUEST,
    REPOSITORY_KINDS,
)
lazy from hq.domains.control_plane.observations.host import CONTAINER_CHANGED
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import own_operation

from .app_releases import APPLIES, CARRIED, RELEASED, UNDOES, UNKNOWN
from .command_fields import Describe
from .command_target import Addressed
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .projection import projected
from .record_errors import HostRefusal, PolicyError, Refused, Sentence, StaleRecord, worded
from .records.fields import RecordId
from .resource_operations import (
    ACTION_CAPABILITY,
    REFUSED as REFUSAL,
    OperationAsked,
    acting_for,
    declare_one,
    queue_carried,
    request_step,
)
from .run_readings import Stated, StatedKind
from .security import Capability
from .tone import Tone
from .ui import counted, ended
lazy from . import app_update_deployments as deployments, cadence
lazy from .absence import NoneHeld, Unreadable
lazy from .app_releases import PULLED, RECEIPT, AppRelease, PullReceipt, Pulls, carried_by, commit_lines, read_as
lazy from .app_update_flow import UPDATE as SEQUENCE, again
lazy from .app_updates import (
    Approval,
    AppUpdate,
    Managed,
    app_updates,
    head_of,
    managed_by,
    merged_apps,
    merged_as,
    merged_of,
    of_pull,
    update_state,
)
lazy from .approval_review import ChangePreview, asked_with
lazy from .approval_subjects import Change, every_call
lazy from .automation_adoption import AdoptedProcedure, operation_registry
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_runs import (
    may_run,
    queue_follow_up,
    queue_run,
)
lazy from .automation_verdict import CHANGED, outdated, runnable
lazy from .capabilities import Consented, consent
lazy from .card_items import Answer
lazy from .containers.findings import UPDATE
lazy from .containers.running import Container
lazy from .entity_links import declared_link
lazy from .findings.model import opens
lazy from .github_estate import repositories, repository_for
lazy from .images import ImageRef
lazy from .infrastructure import save_carried, save_managed_resource
lazy from .instance_rows import Carried, Move, carried, handed, named_by, rows
lazy from .labels import capfirst, dotted, lower_first, short_commit
lazy from .machines import served_by
lazy from .payload_words import changed_words
lazy from .playbook_reach import LoginRefused
lazy from .quoted import Quoted
lazy from .run_evidence import stated
lazy from .run_reads import StatedReading
lazy from .security import held_now
lazy from .sequence_steps import Flow
lazy from .tables import Fact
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
APPROVE: str = ACTION_CAPABILITY[OperationRequest.Action.MERGE]
APPLY = "app_update.apply"


def releases_apps(manifest: AdoptedProcedure) -> bool:
    """Whether ``manifest`` applies app updates: it fixes one, and takes the commit to apply."""

    return UPDATE in manifest.fixes and REVISION in manifest.input_type.model_fields


def applier() -> AdoptedProcedure:
    """The one adopted playbook that applies a merged app update: it fixes an
    image update and takes the commit to apply. Refused for none, and for
    more than one, which HQ never chooses between."""

    found = [manifest for manifest in operation_registry().values() if releases_apps(manifest)]
    if not found:
        raise PolicyError(f"No adopted playbook applies app updates. Adopt one on {PLAYBOOKS}.")
    if len(found) > 1:
        raise PolicyError(
            f"{counted(len(found), 'adopted playbook applies', 'adopted playbooks apply')} an app update. Adopt only one."
        )
    return found[0]


def _updates(named: Mapping[str, Any]) -> tuple[AppUpdate, ...] | None:
    """The open update of each app the pull request ``named`` moves."""

    return of_pull(f"{named.get('repository')}#{named.get('number')}") or None


def _approving(command: ApproveUpdateCommand | None, updates: tuple[AppUpdate, ...]) -> Change | Refused:
    """What an approval is of: the head, every pin before and after, what the
    new pins fix and bring, the run that applies the merge, every other app
    it releases and each commit it applies beside its own, so a moved head, a
    changed pin, a new adoption or another merge stales it. One HQ is moving already is answered with where
    it stands (``approve_update``)."""

    first, items = updates[0], _moved(updates)
    then, beside = None, {}
    if command is not None and first.head != command.head_sha:
        raise StaleRecord("The update has a new head commit since you reviewed it. Review it again.")
    if _at_work(items) is None:
        for update in updates:
            if (held := approval_of(update).held) is not None:
                return held
        manifest = applier()
        then, beside = _bound(manifest, applied_on(manifest, items)), releasing(items)
    # The open pull request, by the `owner/name#number` its reading is titled.
    return Change(
        kind=OPEN_PULL_REQUEST,
        key=first.pull_request,
        read={
            "head": first.head,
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
            "fixes": sorted({each.id for update in updates for each in update.fixes}),
            "brings": sorted({each.id for update in updates for each in update.brings}),
            "then": then,
            **beside,
        },
        again=True,
    )


# The pull request's own view of every file it changes, as GitHub names its tab.
FILES = "Files changed"


# What an apply interrupts while a container restarts, by what the container
# does for each name (``machines.Serving``), as a page labels it, and the
# label of the other apps its pull releases.
_INTERRUPTS = {"serves": "Interrupts serving", "resolves": "Interrupts resolving", "routes": "Interrupts routing"}
ALSO = "Also releases"
REACHES = (ALSO, *CARRIED, *_INTERRUPTS.values())


def also_released(items: tuple[Container, ...]) -> tuple[Container, ...]:
    """The other containers a run that applies ``items`` releases on their
    machines (``applied_on``): each of an app its machine's pull releases,
    merged in the same repository (``merged_apps``) and not applied there."""

    managed = managed_by(items[0]) if items else None
    releases = {
        host: _pulls().apps.get(host, ()) for item in items for host in [normalized_hostname(item.machine.name)]
    }
    return tuple(
        item
        for app, behind in sorted((merged_apps(managed.repository) if managed else {}).items())
        for item in behind
        if app in releases.get(normalized_hostname(item.machine.name), ()) and item not in items
    )


def releases_of(items: tuple[Container, ...]) -> dict[str, str]:
    """What ``items`` are released to, by app and any service named apart
    from it: the image their default branch pins, else the commit it builds.
    Keyed by app, since a request's title names each record of a list it holds."""

    return {
        " ".join(dict.fromkeys(filter(None, (managed.app, item.service)))): next(filter(None, merged_as(item)), "")
        for item in items
        if (managed := managed_by(item))
    }


def carries(hosts: Iterable[str], revision: str) -> dict[str, dict[str, Any]]:
    """The commits a release at ``revision`` applies on ``hosts``, as they stand now (``carried_by``)."""

    return carried_by(hosts, revision, repositories().values(), _pulls(), HISTORY_KEPT)


def carried_said(carried: Mapping[str, Mapping[str, Any]]) -> tuple[tuple[str, Answer], ...]:
    """What ``carried_by`` found, as facts say it: each commit by its subject,
    linked, beside its app, and each app HQ cannot tell of, with why."""

    said = []
    for label in (APPLIES, UNDOES):
        each = tuple(
            replace(declared_link(subject, page), detail=app)
            for app, commits in carried.get(label, {}).items()
            for page, subject in commits.items()
        )
        if each:
            said.append((label, Answer(counted(len({commit.url for commit in each}), "commit"), each=each)))
    if untold := carried.get(UNKNOWN):
        apps, why = tuple(map(Quoted, untold)), dotted(*dict.fromkeys(untold.values()))
        short = apps[0] if len(apps) == 1 else counted(len(apps), "app")
        said.append((UNKNOWN, Answer(short, (why,), each=apps[1:] and apps)))
    return tuple(said)


def reach_fact(label: str, answer: Answer) -> Fact:
    """What an approval's card says a release reaches: each commit on a line
    of its own under their count, and any other answer as it is."""

    return Fact(label, answer.short, answer.each) if label in (APPLIES, UNDOES) else Fact(label, answer)


def releasing(items: tuple[Container, ...]) -> dict[str, Any]:
    """What a release of ``items`` at their default branch's head moves beside
    them, as a request binds it: each other app it releases (``releases_of``)
    and each commit it applies (``carried_by``)."""

    managed = managed_by(items[0]) if items else None
    hosts = sorted({normalized_hostname(item.machine.name) for item in items})
    commits = carries(hosts, head_of(managed.repository) if managed else "")
    return {"also": releases_of(also_released(items)), "commits": commits}


def beside_said(bound: Mapping[str, Any]) -> str:
    """What a press moves beside its app, as it is ``bound`` (``releasing``), in its one line; "" for nothing."""

    also = f"also releases {get_text_list(list(bound['also']), 'and')}" if bound.get("also") else ""
    carried = bound.get("commits") or {}
    commits = (lower_first(f"{label} {answer.short}") for label, answer in carried_said(carried) if label != UNKNOWN)
    return str(dotted(also, *commits, "some commits unknown" if carried.get(UNKNOWN) else ""))


def reached(items: tuple[Container, ...], bound: Mapping[str, Any] | None = None) -> tuple[tuple[str, Answer], ...]:
    """What a run that applies ``items`` does beside moving them, by its label
    (``REACHES``), the one rule every place it is pressed says it by: the other
    apps it releases and the commits it applies, as a request ``bound`` them
    or as they stand now, and each name it interrupts while a container
    restarts."""

    others, serving = also_released(items), served_by()
    bound = releasing(items) if bound is None else bound
    released = [
        f"{app} {short_commit(to) if _COMMIT.fullmatch(to) or image is None else image.said}"
        for app, to in (bound.get("also") or {}).items()
        for image in [ImageRef.parse(to)]
    ]
    found: dict[str, set[str]] = {}
    for item in (*items, *others):
        held = serving.get((item.machine.name, item.running.name))
        for does, names in (("serves", held.names), *held.through) if held else ():
            found.setdefault(_INTERRUPTS[does], set()).update(names)
    stops = ((label, tuple(sorted(names))) for label, names in sorted(found.items()) if names)
    return (
        *(((ALSO, Answer(Quoted(get_text_list(released, "and")))),) if released else ()),
        *carried_said(bound.get("commits") or {}),
        *(
            (label, Answer(Quoted(names[0])) if len(names) == 1 else Answer(counted(len(names), "name"), each=names))
            for label, names in stops
        ),
    )


def reaching(shown: ChangePreview, held: Any, items: tuple[Container, ...]) -> ChangePreview:
    """``shown`` with what the run ``held`` ends in reaches, by what it bound."""

    facts = tuple(reach_fact(*said) for said in reached(items, held.baseline))
    return replace(shown, facts=facts, beside=beside_said(held.baseline))


def _shown(held: Any) -> ChangePreview:
    """Each pin it moves and what applying it reaches (``reached``), and the
    files it changes one link away, on GitHub."""

    pins = {
        f"{pin.get('app', '')} {pin.get('service', '')}".strip(): _releases(pin.get("before"), pin.get("after"))
        for pin in held.baseline.get("pins") or ()
    }
    moved = changed_words({pin: was for pin, (was, _now) in pins.items()}, {pin: now for pin, (_, now) in pins.items()})
    # A service named as its app is said once.
    moved = tuple(replace(row, label=" ".join(dict.fromkeys(row.label.split()))) for row in moved)
    # Its subject is the pull request, `owner/name#number`, whose files GitHub shows under its address.
    updates = of_pull(held.resource_key)
    pull = web_url(updates[0].url) if updates else ""
    shown = ChangePreview(
        label="Would change",
        rows=moved,
        lines=(),
        more_label=FILES if pull else "",
        more_url=f"{pull}/files" if pull else "",
    )
    return reaching(shown, held, _moved(updates))


def _apply_shown(held: Any) -> ChangePreview:
    """What it was asked with, and what applying it reaches (``reached``)."""

    return reaching(asked_with(held), held, _behind(held.payload) or ())


def _releases(before: Any, after: Any) -> tuple[str, str]:
    """A pin's two sides, which the consent holds whole, each said as the
    release it names, or whole where both name one release at another digest."""

    was, now = (image.said if (image := ImageRef.parse(side)) else "" for side in (before, after))
    return (was, now) if was != now else (str(before or ""), str(after or ""))


def _parameters(manifest: AdoptedProcedure, revision: str) -> dict[str, Any]:
    """What ``manifest`` is run with: GitHub's commit ``revision``, refused
    where it is none, since a playbook's own input may take any text."""

    if not _COMMIT.fullmatch(revision):
        raise PolicyError("GitHub reported no commit to apply, so nothing ran.")
    try:
        return manifest.input_type.model_validate({REVISION: revision}).model_dump(mode="json")
    except ValidationError as refused:
        raise PolicyError("The playbook refused the commit as its revision, so nothing ran.") from refused


def rows_naming(moving: AppUpdate | Managed) -> tuple[WorkflowInstance, ...]:
    """The open instances that may move the app of ``moving``, or are that update: each that names it, alone."""

    named = Q(carries__moves__icontains=f'"{moving.app}"')
    if isinstance(moving, AppUpdate):
        named |= Q(carries__names__pull_request=moving.pull_request) | Q(carries__names__branch=moving.branch)
    open_named = rows().filter(named, workflow=SEQUENCE.name, ended_at=None)
    return tuple(open_named.filter(carries__names__repository=moving.repository))


def opened_in(among: Iterable[WorkflowInstance], update: AppUpdate) -> WorkflowInstance | None:
    """The open instance ``among`` these that moves ``update``'s pull request,
    or the fix HQ proposes from its branch; None before any is filed."""

    for row in among:
        names = carried(row).names
        if names.get("repository") == update.repository and (
            names.get("pull_request") == update.pull_request or (update.branch and names.get("branch") == update.branch)
        ):
            return row
    return None


def merged_in(among: Iterable[WorkflowInstance], item: Container) -> WorkflowInstance | None:
    """The open instance ``among`` these that brought what its repository's
    default branch moves ``item`` to: the one moving its app to that pin, or, where none
    names it, whose merge made or is making the commit that changed it."""

    managed, (pin, commit) = managed_by(item), merged_as(item)
    for row in among:
        held = carried(row)
        if managed is None or held.names.get("repository") != managed.repository:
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
def approve_update(
    command: ApproveUpdateCommand, *, consented: Consented, current: tuple[AppUpdate, ...]
) -> OperationAsked:
    """Merge the update's pull request at the head reviewed, handing on the
    run that applies the merge where the app runs once GitHub made it."""

    items = _moved(current)
    if (repeated := _at_work(items)) is not None:
        return repeated
    hands = applies_on(items, consented=consented)

    save = partial(save_managed_resource, consented=consented)
    pull, carries, flow = _merging(current, command.head_sha, hands, save)
    return request_step(pull, OperationRequest.Action.MERGE, consented=consented, carries=carries, flow=flow)


def _merging(
    updates: tuple[AppUpdate, ...], head: str, hands: Mapping[str, Any], save: Callable[..., object]
) -> tuple[ManagedResource, dict[str, Any], Flow]:
    """The merge of ``updates`` at ``head``: the pull request's record at
    that head, written by ``save``, what it carries, and the instance it is a
    step of, handed the apply after it (``applies_on``)."""

    repository, number, pull_request = updates[0].repository, updates[0].number, updates[0].pull_request
    spec = {"repository": repository, "number": number, "head_sha": head}
    pull, _ = declare_one(PULL_REQUEST_KIND, spec, save)
    row = opened_in(rows_naming(updates[0]), updates[0])
    flow = SEQUENCE.flow(row.key if row is not None else pull_request, hands=hands)
    return pull, {"head_sha": head}, flow


def merge_fix(asked: OperationRequest, head: str) -> OperationRequest | None:
    """Merge the fix HQ proposed (``app_update_open``) at ``head``, the
    commit HQ made, as the approval of the press ``asked`` is, once for that
    press and head: as its requester, handing on the apply on the machines and
    with the playbook the press fixed (``handed``). None while its checks
    run; refused once they fail, which ends the
    press, where anything else would refuse an approval, or its requester may not run it."""

    names, fixed = named_by(asked), handed(asked)
    updates = tuple(
        update
        for update in app_updates()
        if update.proposed and (update.repository, update.branch) == (names.get("repository"), names.get("branch"))
    )
    if not updates or updates[0].head != head or _at_work(_moved(updates)) is not None:
        return None
    for update in updates:
        # The one file HQ committed, and nothing beside it.
        if not update.whole or update.files != (fixed.get("path"),):
            raise PolicyError("It changes more than the one file HQ committed. Review it on GitHub.")
        # A press is carried through one conclusion of its checks: a running
        # or unread one waits, and a failure ends it, never resumed on a pass.
        if update.checks.state in ("", "pending"):
            return None
        if update.checks.state != "success":
            raise PolicyError("Its checks failed. Run them again, then press Fix again.")
        if reason := _unreviewed(update):
            raise PolicyError(reason)
    manifest, hosts = _approved_playbook(fixed)
    if _unnamed(fixed, hosts, head_of(updates[0].repository)):
        raise PolicyError("It would apply commits its approval did not name. Press Fix again to review them.")
    runnable(manifest, hosts)
    acting = acting_for(asked)
    may_run(manifest, held_now(acting))
    save = partial(save_carried, principal=acting)
    with own_operation(asked, operation=APPROVE, principal=acting):
        pull, carries, flow = _merging(updates, head, fixed, save)
    once = f"fix:{asked.pk}:{head}"
    return queue_carried(pull, OperationRequest.Action.MERGE, asked=asked, once=once, carries=carries, flow=flow)


def _approved_playbook(fixed: Mapping[str, Any]) -> tuple[AdoptedProcedure, tuple[str, ...]]:
    """The playbook a step hands on, refused unless it is still at the revision
    approved, and the machines it runs on, whose run's verdict its queueing asks."""

    if outdated(fixed):
        raise PolicyError(CHANGED)
    return operation_registry()[str(fixed["operation"])], tuple(str(host) for host in fixed.get("hosts") or ())


def _unnamed(fixed: Mapping[str, Any], hosts: tuple[str, ...], revision: str) -> bool:
    """Whether a release at ``revision`` applies a commit its approval, as
    ``fixed`` (``applies_on``), did not name."""

    return not set(commit_lines(carries(hosts, revision))) <= set(fixed.get("commits") or ())


def _applier_for(consented: Consented) -> AdoptedProcedure:
    """The playbook that applies an app update (``applier``), refused unless the person who consented may run it."""

    manifest = applier()
    may_run(manifest, consent(consented).principal)
    return manifest


def applies_on(items: tuple[Container, ...], *, consented: Consented) -> dict[str, Any]:
    """The playbook that would apply a change to ``items``, the machines it
    runs on and the commits it applies there, as a press fixes them for the
    steps after it (``merge_fix``, ``apply_merged``)."""

    manifest = _applier_for(consented)
    return {**_bound(manifest, applied_on(manifest, items)), "commits": commit_lines(releasing(items)["commits"])}


def _at_work(items: tuple[Container, ...]) -> OperationAsked | None:
    """Where HQ's move of the update of ``items`` stands while it moves it (``again``), else None."""

    state = update_state(items[0]) if items else None
    return again(state) if state is not None else None


def _bound(manifest: AdoptedProcedure, hosts: tuple[str, ...]) -> dict[str, Any]:
    """The playbook as approved and the machines it runs on, which a run binds."""

    return {"operation": manifest.id, "revision": manifest.revision, "hosts": list(hosts)}


def _run_input(manifest: AdoptedProcedure, revision: str, hosts: tuple[str, ...]) -> dict[str, Any]:
    """What a run of ``manifest`` at ``revision`` on ``hosts`` is queued with."""

    return {**_bound(manifest, hosts), "parameters": _parameters(manifest, revision)}


def _moved(updates: tuple[AppUpdate, ...]) -> tuple[Container, ...]:
    """The containers ``updates`` move."""

    return tuple(item for update in updates for item in update.containers)


def applied_on(manifest: AdoptedProcedure, items: tuple[Container, ...]) -> tuple[str, ...]:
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


def _behind(named: Mapping[str, Any]) -> tuple[Container, ...] | None:
    """The containers of the app ``named`` that run something older than its default branch pins."""

    repository = repository_for(named.get("repository", ""))
    return (merged_of(repository.name, named.get("app", "")) if repository else ()) or None


def _applying(command: ApplyUpdateCommand | None, items: tuple[Container, ...]) -> Change | Refused:
    """What an apply is of: the head, the run that applies it, every other
    app it releases and each commit it applies. One HQ is moving already is answered with where
    it stands (``apply_update``)."""

    if (managed := managed_by(items[0])) is None:
        raise StaleRecord("HQ no longer reads the repository that holds its Compose files. Look again.")
    head, then, beside = head_of(managed.repository), None, {}
    if command is not None and head != command.head_sha:
        raise StaleRecord("Its default branch has a new head since you looked. Look again.")
    if _at_work(items) is None:
        if (held := apply_of(managed.repository, head, items).held) is not None:
            return held
        manifest = applier()
        then, beside = _run_input(manifest, head, applied_on(manifest, items)), releasing(items)
    return Change(kind=APPLY, key="", read={"app": managed.app, "head": head, "then": then, **beside}, again=True)


@transaction.atomic
def apply_update(
    command: ApplyUpdateCommand, *, consented: Consented, current: tuple[Container, ...]
) -> OperationAsked:
    """Run the playbook that applies app updates at the default branch's head,
    where a container of the app still runs a pin from before it."""

    if (repeated := _at_work(current)) is not None:
        return repeated
    manifest = _applier_for(consented)
    hosts = applied_on(manifest, current)
    row = merged_in(rows_naming(Managed(command.repository, command.app, "", "")), current[0])
    flow = SEQUENCE.flow(row.key if row is not None else f"{command.repository}:{command.app}")
    bound = _run_input(manifest, command.head_sha, hosts)
    return queue_run(manifest, bound, reason="", consented=consented, flow=flow)


def after_apply(run: OperationRequest) -> dict[str, Any]:
    """What an apply starts: its deployment on each machine, under way as it
    begins and as it went once it ended, and then a read of the containers it
    may have moved, so its health check says now what it left them as."""

    if run.completed_at is None:
        return deployments.asked(run)
    cadence.ask(reads=CONTAINER_CHANGED)
    # Its own savepoint, so a refused deployment keeps the read and says itself as ``follow`` does.
    try:
        with transaction.atomic():
            succeeded = run.state == OperationRequest.State.SUCCEEDED
            return deployments.asked(run, pulls_applied(stated(run.result or {})) if succeeded else ())
    except PolicyError as refused:
        return {REFUSAL: str(refused)}


def apply_merged(merge: OperationRequest) -> dict[str, str]:
    """Queue the run that applies the commit a merge made, once it landed."""

    if merge.state != OperationRequest.State.SUCCEEDED:
        return {}
    # GitHub is read again now, so the pull request reads merged before its apply ends.
    cadence.ask(reads=REPOSITORY_KINDS, subject=named_by(merge).get("repository", ""))
    # GitHub's sha is the one value the approval did not fix.
    sha = _merge_commit(merge)
    manifest, hosts = _approved_playbook(handed(merge))
    # What landed before the merge, since GitHub squashes it onto the branch as it stands.
    onto = str(((merge.result or {}).get("status") or {}).get("onto") or "")
    if _unnamed(handed(merge), hosts, onto):
        raise PolicyError("It would apply commits its approval did not name. Apply it to review them.")
    # The apply is its approver's while they may still run it.
    may_run(manifest, held_now(acting_for(merge)))
    bound = _run_input(manifest, sha, hosts)
    return {"run": str(queue_follow_up(manifest, bound, asked=merge, once=f"{manifest.id}:{sha}").pk)}


# What each command that ends in a run of that playbook asks of its caller.
RUNS_ITS_PLAYBOOK = "Refuse unless you may run the one adopted playbook that applies app updates."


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
            addressed=Addressed(
                find=_updates, missing="No open app update is that pull request.", by=("repository", "number")
            ),
            change=_approving,
            waits=every_call,
            approves=True,
            shown=_shown,
            execution_notes=(
                RUNS_ITS_PLAYBOOK,
                (
                    "Queue the merge at that head; once GitHub makes the merge commit, queue one run of the "
                    "playbook with the commit as its revision on the machines the app runs on. Each runs as you, "
                    "a step of the update."
                ),
            ),
            label="Approve update",
            verb="Approve",
            wants="merge and apply an app update",
            tools=("github_app",),
        ),
        CapabilitySpec(
            APPLY,
            "Apply the release an app's default branch pins where it runs something older.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApplyUpdateCommand,
            apply_update,
            addressed=Addressed(
                find=_behind,
                missing="Every container of that app runs what its default branch pins.",
                by=("repository", "app"),
            ),
            change=_applying,
            waits=every_call,
            shown=_apply_shown,
            execution_notes=(
                RUNS_ITS_PLAYBOOK,
                "Queue one run of the playbook with the head as its revision, as you.",
            ),
            label="Apply update",
            verb="Apply",
            wants="apply an app update",
            tools=("github_app",),
        ),
    )


def _unreviewed(update: AppUpdate) -> Sentence:
    """Why ``update`` is a person's to review on GitHub before it is approved there, "" where it is not."""

    if not update.renovates:
        return worded("HQ did not open it from this repository. Review it on GitHub.")
    if not update.onto_default:
        return worded("It merges into a branch other than its default. Review it on GitHub.")
    if not update.whole:
        return worded("HQ could not read every file it changes. Review it on GitHub.")
    if not update.within_apps:
        return worded("It changes files outside the apps it updates. Review it on GitHub.")
    if not update.readable:
        return worded("HQ could not read the images this update moves from its Compose files. Review it on GitHub.")
    return worded("")


def _unapprovable(update: AppUpdate) -> Approval | None:
    """What holds approving ``update`` back as it stands, None where nothing does."""

    if said := _unreviewed(update):
        return Approval(Refused(said), clears="Review it on GitHub")
    if (checks := update.checks.state) == "pending":
        running = Refused("Its checks are running. Approve it once they pass.", settles=True)
        return Approval(running, clears="Wait for its checks")
    if checks != "success":
        failed = update.checks_said.run
        # A refusal that waits on someone outside clears once a newer head passes, with nothing to open now.
        if (known := update.checks_said.refused) is not None and known.waits:
            return Approval(Refused(known.waits, settles=True), clears=known.waits.removesuffix("."), waits=True)
        return Approval(
            Refused("Its checks are not passing. Approve it once they pass."),
            clears="Open its checks",
            run=opens("Open failing check", failed) if failed else None,
        )
    return None


# Why GitHub refused a merge (``github.GitHubMergeRefusal``), as the update says it.
REFUSED = {
    "head_moved": ("Merge refused", "GitHub says the head moved after the approval"),
    "not_mergeable": ("Merge refused", "GitHub says it cannot merge it as it stands"),
    "checks_failing": ("Merge refused", "GitHub says its checks fail"),
    "checks_pending": ("Merge held", "Its checks have not all passed"),
    "not_installed": ("Merge refused", "HQ's GitHub App is not installed on its repository"),
    "not_default_branch": ("Merge refused", "GitHub says it merges into a branch other than its default"),
}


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
    release = read_as(AppRelease, record)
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
    receipt = read_as(PullReceipt, record)
    if receipt is None:
        said, tone = Unreadable("not a pull receipt").words, Tone.NEUTRAL
    elif receipt.applied:
        return Stated(title, "Applied", Tone.GOOD, "")
    elif receipt.ok:
        said, tone = f"Apps released, unit failed: {receipt.unit_result}", Tone.SERIOUS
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


def pulls_applied(readings: Iterable[StatedReading]) -> frozenset[str]:
    """The machines whose pull a run's readings say applied the revision it asked."""

    receipts = [
        (each["host"], read_as(PullReceipt, record))
        for each in readings
        if each["kind"] == RECEIPT
        for record in each["records"]
    ]
    return frozenset(host for host, receipt in receipts if receipt is not None and receipt.applied)


def applied_at(machine: str, app: str) -> str:
    """The revision ``machine`` last released ``app`` at: that of the newest
    run there whose ``apps.pull`` reading has the app released, however the
    run ended, or "" where none has."""

    released = _pulls().released
    return released.get((normalized_hostname(machine), app), "")


@projected
def _pulls() -> Pulls:
    """Read once, since a page asks it of every app it draws."""

    runs = OperationRequest.objects.filter(
        action=OperationRequest.Action.RUN, result__stated__has_key="readings"
    ).order_by("-created_at")
    released: dict[tuple[str, str], str] = {}
    apps: dict[str, frozenset[str]] = {}
    for run in runs.only("input", "result").iterator():
        revision = str(((run.input or {}).get("parameters") or {}).get(REVISION) or "")
        for host, readings in (run.result["stated"]["readings"] or {}).items():
            pulled = [release for each in (readings or {}).get(PULLED) or () if (release := read_as(AppRelease, each))]
            if pulled:
                apps.setdefault(host, frozenset(release.project for release in pulled))
            for release in pulled:
                if release.result == RELEASED:
                    released.setdefault((host, release.project), revision)
    return Pulls(released, apps)


def approval_of(update: AppUpdate) -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    does = f"Merges {update.label} and applies its merge commit"
    return _approval(_moved(of_pull(update.pull_request)), does, _unapprovable(update))


def held_back(items: tuple[Container, ...]) -> Refused | None:
    """Why a change to ``items`` could not be applied now, as an approval of it
    would be held back (``_approval``); None where it could."""

    return _approval(items, "").held


def apply_of(repository: str, head: str, items: tuple[Container, ...]) -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    return _approval(items, f"Applies {repository} at {short_commit(head)}")


def _approval(items: tuple[Container, ...], does: str, refused: Approval | None = None) -> Approval:
    """Its press held back while no one playbook applies it, it is
    ``refused`` already, that playbook does not run where
    ``items`` run, or a run of it could not be asked (``runnable``)."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(Refused(str(refusal)), clears="Adopt its playbook", adopt=True)
    if refused is not None:
        return refused
    try:
        hosts = applied_on(manifest, items)
        runnable(manifest, hosts)
    except ReleasedElsewhere as refusal:
        return Approval(Refused(str(refusal)), clears="Released by another playbook")
    except LoginRefused as refusal:
        return Approval(Refused(str(refusal)), clears="Authorize its run's login", login=True)
    except HostRefusal as refusal:
        return Approval(Refused(str(refusal)), clears="Check its playbook")
    reaches = (f"{label} {answer.short}" for label, answer in reached(items))
    return Approval(said=" ".join(map(ended, (f"{does} on {get_text_list(list(hosts), 'and')}", *reaches))))
