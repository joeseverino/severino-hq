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
from pydantic import Field

from hq.domains.control_plane.models import ManagedResource, OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_adapters.github import COMMIT, PULL_REQUEST_KIND, REPOSITORY
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.github import (
    PULL_REQUEST_KIND as OPEN_PULL_REQUEST,
    REPOSITORY_KINDS,
)
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import own_operation

from .app_releases import APPLIES, CARRIED, UNDOES, UNKNOWN
from .command_fields import Describe
from .command_target import Addressed
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import HostRefusal, PolicyError, Refused, Sentence, StaleRecord, worded
from .records.fields import RecordId
from .resource_operations import (
    ACTION_CAPABILITY,
    OperationAsked,
    acting_for,
    declare_one,
    queue_carried,
    request_step,
)
from .security import Capability
from .ui import counted, ended
lazy from . import cadence
lazy from .app_release_runs import (
    SETUPS,
    applier,
    applier_for,
    binding,
    carries,
    named_on,
    pulls,
    release_after,
    run_input,
    setups_of,
    still_approved,
    under_way,
)
lazy from .app_update_flow import UPDATE as SEQUENCE, again
lazy from .app_updates import (
    Approval,
    AppUpdate,
    Managed,
    app_updates,
    brought,
    head_of,
    managed_by,
    managed_containers,
    merged_apps,
    merged_as,
    merged_of,
    of_pull,
    update_state,
)
lazy from .approval_review import ChangePreview, asked_with
lazy from .approval_subjects import Change, every_call
lazy from .automation_adoption import ADOPTION, adopts_said
lazy from .automation_heads import setup_ahead
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import queue_run
lazy from .automation_sources import being_scanned, scan_pushed
lazy from .automation_verdict import runnable
lazy from .capabilities import Consented, consent
lazy from .card_items import Answer
lazy from .containers.running import Container
lazy from .display_words import Code
lazy from .entity_links import Kind, declared_link, entity_link
lazy from .findings.model import opens
lazy from .github_estate import repository_for
lazy from .images import ImageRef
lazy from .infrastructure import save_carried
lazy from .instance_rows import Carried, Move, carried, handed, named_by, rows
lazy from .labels import Listed, dotted, lower_first, short_commit
lazy from .machines import served_by
lazy from .payload_words import changed_words
lazy from .playbook_reach import LoginRefused
lazy from .quoted import Quoted
lazy from .sequence_steps import Flow
lazy from .tables import Fact
lazy from .tone import Phrase
lazy from .web_addresses import web_url

_COMMIT = re.compile(COMMIT)


@dataclass(frozen=True, slots=True)
class ApproveUpdateCommand:
    """The update to approve, at the head commit you reviewed."""

    repository: Annotated[
        str, Field(pattern=REPOSITORY, max_length=140), Describe("As owner/name.", api="The repository it is open in.")
    ]
    number: Annotated[RecordId, Describe("Its pull request's number.")]
    head_sha: Annotated[
        str,
        Field(pattern=COMMIT),
        Describe(api="The head commit you reviewed, the update's `head`; a head that moved since is refused."),
    ]


APPROVE: str = ACTION_CAPABILITY[OperationRequest.Action.MERGE]
APPLY = "app_update.apply"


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
        then, beside = binding(manifest, applied_on(manifest, items)), releasing(items)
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
# The files of the apps it applies where their default branch moves no image.
EDITS = "Edits"
# What a setup goes on to, and the most apps it names on a machine before it counts them.
THEN_RELEASES = "Then releases"
_NAMED: Final = 3
REACHES = (ALSO, *CARRIED, EDITS, *_INTERRUPTS.values())


def also_released(items: tuple[Container, ...]) -> tuple[Container, ...]:
    """The other containers a run that applies ``items`` releases on their
    machines (``applied_on``): each of an app its machine's pull releases,
    merged in the same repository (``merged_apps``) and not applied there."""

    managed = managed_by(items[0]) if items else None
    releases = {
        host: pulls().releases.get(host, ()) for item in items for host in [normalized_hostname(item.machine.name)]
    }
    return tuple(
        item
        for app, behind in sorted((merged_apps(managed.repository) if managed else {}).items())
        for item in behind
        if app in releases.get(normalized_hostname(item.machine.name), ()) and item not in items
    )


def releases_of(items: tuple[Container, ...]) -> dict[str, str]:
    """What ``items`` are released to, by app and any service named apart
    from it: the image their default branch pins, else the commit that changed
    what its release reads.
    Keyed by app, since a request's title names each record of a list it holds."""

    return {
        " ".join(dict.fromkeys(filter(None, (managed.app, item.service)))): next(filter(None, merged_as(item)), "")
        for item in items
        if (managed := managed_by(item))
    }


def carried_said(
    carried: Mapping[str, Mapping[str, Any]], items: Iterable[Container] = ()
) -> tuple[tuple[str, Answer], ...]:
    """What ``carried_by`` found, as facts say it: each commit by its subject,
    linked, beside its app, said where a release of ``items`` applies it
    ahead of its setup (``setup_ahead``), and each app HQ cannot tell of, with why."""

    ahead = set[str]().union(*(setup_ahead(normalized_hostname(item.machine.name)).commits for item in items))
    said = []
    for label in (APPLIES, UNDOES):
        each = tuple(
            replace(declared_link(subject, page), detail=str(dotted(app, "setup not applied" if page in ahead else "")))
            for app, commits in carried.get(label, {}).items()
            for page, subject in commits.items()
        )
        if each:
            pages = {commit.url for commit in each}
            short = counted(len(pages), "commit")
            if waits := len(pages.intersection(ahead)):
                short = f"{short}, {counted(waits, 'setup not applied', 'setups not applied')}"
            said.append((label, Answer(short, each=each)))
    if untold := carried.get(UNKNOWN):
        apps, why = tuple(map(Quoted, untold)), dotted(*dict.fromkeys(untold.values()))
        short = apps[0] if len(apps) == 1 else counted(len(apps), "app")
        said.append((UNKNOWN, Answer(short, (why,), each=apps[1:] and apps)))
    return tuple(said)


def reach_fact(label: str, answer: Answer) -> Fact:
    """What an approval's card says a release reaches: each commit on a line
    of its own under their count, each app released next on one, each name it
    interrupts, what an adoption lets a run do over how many playbooks change, and
    any other answer as it is."""

    if label in _INTERRUPTS.values() and answer.each:
        return Fact(label, answer.each[0] if len(answer.each) == 1 else Listed(*answer.each))
    if label == THEN_RELEASES:
        return Fact(label, answer.each)
    if label == ADOPTION and answer.tone:
        return Fact(label, tuple(Phrase(str(gain), answer.tone) for gain in answer.each), answer.short)
    counted_out = label in (APPLIES, UNDOES, EDITS, ADOPTION)
    return Fact(label, answer.short, answer.each) if counted_out else Fact(label, answer)


def releasing(items: tuple[Container, ...]) -> dict[str, Any]:
    """What a release of ``items`` at their default branch's head moves beside
    them, as a request binds it: each other app it releases (``releases_of``),
    each commit it applies (``carried_by``) and each file those that move no
    image bring (``brought``)."""

    managed = managed_by(items[0]) if items else None
    hosts = sorted({normalized_hostname(item.machine.name) for item in items})
    commits = carries(hosts, head_of(managed.repository) if managed else "")
    files = sorted({path for item in items if not merged_as(item)[0] for path in brought(item).files})
    return {
        "also": releases_of(also_released(items)),
        "commits": commits,
        **({"files": files} if files else {}),
    }


def beside_said(items: tuple[Container, ...], bound: Mapping[str, Any]) -> str:
    """What a press that moves ``items`` moves beside them, as it is ``bound``
    (``releasing``), in its one line; "" for nothing."""

    also = f"also releases {get_text_list(list(bound['also']), 'and')}" if bound.get("also") else ""
    carried = bound.get("commits") or {}
    said = carried_said(carried, items)
    commits = (lower_first(f"{label} {answer.short}") for label, answer in said if label != UNKNOWN)
    return str(dotted(also, *commits, "some commits unknown" if carried.get(UNKNOWN) else ""))


def reached(
    items: tuple[Container, ...], bound: Mapping[str, Any] | None = None, *, edits: Iterable[str] = ()
) -> tuple[tuple[str, Answer], ...]:
    """What a run that applies ``items`` does beside moving them, by its label
    (``REACHES``), the one rule every place it is pressed says it by: the other
    apps it releases, the commits it applies and the files they change, as a
    request ``bound`` them or as they stand now, beside those an open pull
    request ``edits``, and each name it interrupts while a container restarts."""

    others = also_released(items)
    bound = releasing(items) if bound is None else bound
    files = tuple(map(Code, sorted({*(bound.get("files") or ()), *edits})))
    released = [
        f"{app} {short_commit(to) if _COMMIT.fullmatch(to) or image is None else image.said}"
        for app, to in (bound.get("also") or {}).items()
        for image in [ImageRef.parse(to)]
    ]
    return (
        *(((ALSO, Answer(Quoted(get_text_list(released, "and")))),) if released else ()),
        *carried_said(bound.get("commits") or {}, items),
        *(((EDITS, Answer(counted(len(files), "file"), each=files)),) if files else ()),
        *interrupts((*items, *others)),
    )


def release_said(release: Mapping[str, Any]) -> tuple[tuple[str, Answer], ...]:
    """The release after a setup, as ``release_of`` binds it: its apps on each
    machine, each beside its commits there or why HQ cannot tell, and each
    name it interrupts."""

    commits = release.get("commits") or {}
    if not commits:
        return ()
    releases = {
        host: {app for label in (APPLIES, UNKNOWN) for app in each.get(label, ())} for host, each in commits.items()
    }
    places = [
        f"{get_text_list(sorted(apps), 'and') if len(apps) <= _NAMED else counted(len(apps), 'app')} on {host}"
        for host, apps in releases.items()
    ]
    lines = tuple(
        dotted(
            Quoted(f"{app.removesuffix(f' on {host}')} on {host}"),
            lower_first(label) if label == UNDOES else None,
            *((found,) if label == UNKNOWN else (declared_link(said, page) for page, said in found.items())),
        )
        for host, each in commits.items()
        for label in CARRIED
        for app, found in each.get(label, {}).items()
    )
    moved = [
        item
        for item, managed in managed_containers()
        if managed.app in releases.get(normalized_hostname(item.machine.name), ())
    ]
    return ((THEN_RELEASES, Answer(Quoted(get_text_list(places, "and")), each=lines)), *interrupts(moved))


def applies_said(
    commits: Mapping[str, Any], release: Mapping[str, Any], adopts: Mapping[str, Any]
) -> tuple[tuple[str, Answer], ...]:
    """What applying a head does beside what its preview lists, as its
    approval binds each: the commits it applies, the release it goes on to and
    what it adopts, which leads where that lets a run do more."""

    adopted = adopts_said(adopts)
    then = (*carried_said(commits), *release_said(release))
    return (*adopted, *then) if any(answer.tone for _label, answer in adopted) else (*then, *adopted)


def interrupts(items: Iterable[Container]) -> tuple[tuple[str, Answer], ...]:
    """Each name ``items`` answer for, which their restart interrupts, by what they do for it."""

    serving, found = served_by(), dict[str, set[str]]()
    for item in items:
        held = serving.get((item.machine.name, item.running.name))
        for does, names in (("serves", held.names), *held.through) if held else ():
            found.setdefault(_INTERRUPTS[does], set()).update(names)
    stops = ((label, tuple(sorted(names))) for label, names in sorted(found.items()) if names)
    return tuple(
        (
            label,
            Answer(
                Quoted(names[0]) if len(names) == 1 else counted(len(names), "name"),
                each=tuple(entity_link(Kind.SERVICE, name) for name in names),
            ),
        )
        for label, names in stops
    )


def reaching(shown: ChangePreview, held: Any, items: tuple[Container, ...]) -> ChangePreview:
    """``shown`` with what the run ``held`` ends in reaches, by what it bound."""

    facts = tuple(reach_fact(*said) for said in reached(items, held.baseline))
    return replace(shown, facts=facts, beside=beside_said(items, held.baseline))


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
    save = partial(save_carried, principal=consent(consented).principal)
    pull, carries, flow = _merging(current, command.head_sha, hands, save)
    return request_step(pull, OperationRequest.Action.MERGE, consented=consented, carries=carries, flow=flow)


def _merging(
    updates: tuple[AppUpdate, ...], head: str, hands: Mapping[str, Any], save: Callable[..., object]
) -> tuple[ManagedResource, dict[str, Any], Flow]:
    """The merge of ``updates`` at ``head``: the pull request's record at
    that head, written by ``save``, what it carries, and the instance it is a
    step of, handed the apply after it (``applies_on``) and each setup its commit is applied by first."""

    repository, number, pull_request = updates[0].repository, updates[0].number, updates[0].pull_request
    spec = {"repository": repository, "number": number, "head_sha": head}
    pull, _ = declare_one(PULL_REQUEST_KIND, spec, save)
    row = opened_in(rows_naming(updates[0]), updates[0])
    setups = setups_of(repository, updates[0].files or ())
    flow = SEQUENCE.flow(row.key if row is not None else pull_request, hands={**hands, SETUPS: setups})
    return pull, {"head_sha": head}, flow


def merge_fix(asked: OperationRequest, *, head: str) -> dict[str, Any]:
    """Merge the fix HQ proposed (``app_update_open``) at ``head``, the
    commit HQ made, as the approval of the press ``asked`` is, once for that
    press and head: as its requester, handing on the apply on the machines and
    with the playbook the press fixed (``handed``). Nothing while its checks
    run; refused once they fail, its pull request closed or its branch moved,
    which ends the press, where anything else would refuse an approval, or its requester may not run it."""

    names, fixed = named_by(asked), handed(asked)
    updates = tuple(
        update
        for update in app_updates()
        if update.proposed and (update.repository, update.branch) == (names.get("repository"), names.get("branch"))
    )
    if not updates or updates[0].head != head:
        repository = repository_for(names.get("repository", ""))
        read_at = repository.observed_at if repository is not None else None
        # Only a reading taken since says so.
        if read_at is None or asked.completed_at is None or read_at < asked.completed_at:
            return {}
        raise PolicyError("Its branch has a commit HQ did not make." if updates else "GitHub lists it as open no more.")
    if _at_work(_moved(updates)) is not None:
        return {}
    for update in updates:
        # The one file HQ committed, and nothing beside it.
        if not update.whole or update.files != (fixed.get("path"),):
            raise PolicyError("It changes more than the one file HQ committed. Review it on GitHub.")
        # A press is carried through one conclusion of its checks: a running
        # or unread one waits, and a failure ends it, never resumed on a pass.
        if update.checks.state in ("", "pending"):
            return {}
        if update.checks.state != "success":
            raise PolicyError("Its checks failed. Run them again, then press Fix again.")
        if reason := _unreviewed(update):
            raise PolicyError(reason)
    runnable(*still_approved(asked, head_of(updates[0].repository)))
    acting = acting_for(asked)
    save = partial(save_carried, principal=acting)
    with own_operation(asked, operation=APPROVE, principal=acting):
        pull, carries, flow = _merging(updates, head, fixed, save)
    once = f"fix:{asked.pk}:{head}"
    merge = queue_carried(pull, OperationRequest.Action.MERGE, asked=asked, once=once, carries=carries, flow=flow)
    return {"merge": str(merge.pk)}


def applies_on(items: tuple[Container, ...], *, consented: Consented) -> dict[str, Any]:
    """The playbook that would apply a change to ``items``, the machines it
    runs on and the commits it applies there, as a press fixes them for the
    steps after it (``merge_fix``, ``apply_merged``)."""

    manifest, managed = applier_for(consented), managed_by(items[0]) if items else None
    hosts = applied_on(manifest, items)
    return {**binding(manifest, hosts), "commits": named_on(hosts, head_of(managed.repository) if managed else "")}


def _at_work(items: tuple[Container, ...]) -> OperationAsked | None:
    """Where HQ's move of the update of ``items`` stands while it moves it (``again``), else None."""

    state = update_state(items[0]) if items else None
    return again(state) if state is not None else None


def _moved(updates: tuple[AppUpdate, ...]) -> tuple[Container, ...]:
    """The containers ``updates`` move."""

    return tuple(item for update in updates for item in update.containers)


def applied_on(manifest: AdoptedProcedure, items: tuple[Container, ...]) -> tuple[str, ...]:
    """The machines an update of ``items`` applies on: each one they run on,
    refused where the playbook may not run, or where the machine states the
    apps it releases and this is none of them. The playbook releases every
    app of the machine it runs on and, for a commit that moves only another
    machine's, answers ok with each left as it ran, so a run anywhere else
    would apply nothing and say it did."""

    hosts = tuple(sorted({normalized_hostname(item.machine.name) for item in items}))
    if not hosts:
        raise PolicyError("HQ reads no container of the app, so it has no machine to apply it on.")
    if not all(manifest.admits(MACHINE_KIND, host) for host in hosts):
        raise PolicyError("The playbook that applies it does not run on every machine the app runs on.")
    releases = pulls().releases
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
        Describe(api="The default branch's head you saw, the repository's `head`; a head that moved since is refused."),
    ]


def _behind(named: Mapping[str, Any]) -> tuple[Container, ...] | None:
    """The containers of the app ``named`` that run ``behind`` its default branch."""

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
        then, beside = run_input(manifest, head, applied_on(manifest, items)), releasing(items)
    return Change(kind=APPLY, key="", read={"app": managed.app, "head": head, "then": then, **beside}, again=True)


@transaction.atomic
def apply_update(
    command: ApplyUpdateCommand, *, consented: Consented, current: tuple[Container, ...]
) -> OperationAsked:
    """Run the playbook that applies app updates at the default branch's head,
    where a container of the app still runs ``behind`` it."""

    if (repeated := _at_work(current)) is not None:
        return repeated
    manifest = applier_for(consented)
    hosts = applied_on(manifest, current)
    row = merged_in(rows_naming(Managed(command.repository, command.app, "", "")), current[0])
    flow = SEQUENCE.flow(row.key if row is not None else f"{command.repository}:{command.app}")
    bound = run_input(manifest, command.head_sha, hosts)
    return queue_run(manifest, bound, reason="", consented=consented, flow=flow)


def releasing_now(item: Container) -> bool:
    """Whether a release under way applies what ``item`` is ``behind`` by."""

    if (managed := managed_by(item)) is None or (held := repository_for(managed.repository)) is None:
        return False
    changed = (each["sha"] for each in held.history if managed.app in each.get("apps", ()))
    commit = merged_as(item)[1] or next(changed, "")
    page = f"{normalized_hostname(item.machine.name)} {APPLIES} {managed.app} {held.url}/commit/{commit}"
    return bool(commit) and page in under_way()


def apply_merged(merge: OperationRequest) -> dict[str, str]:
    """Queue the run that applies the commit a merge made, once it landed, but
    where that commit changes a setup: its apply goes on to it (``after_setup``)."""

    if merge.state != OperationRequest.State.SUCCEEDED:
        return {}
    # GitHub is read again now, so the pull request reads merged before its apply ends.
    cadence.ask(reads=REPOSITORY_KINDS, subject=named_by(merge).get("repository", ""))
    if handed(merge).get(SETUPS):
        scan_pushed(named_by(merge).get("repository", ""), _merge_commit(merge))
        return {}
    # GitHub's sha is the one value the approval did not fix.
    sha = _merge_commit(merge)
    # What landed before the merge, since GitHub squashes it onto the branch as it stands.
    onto = str(((merge.result or {}).get("status") or {}).get("onto") or "")
    once = f"{handed(merge).get('operation', '')}:{sha}"
    return release_after(merge, sha, once=once, onto=onto)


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
            "Apply an app's default branch where the app runs something from before it.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApplyUpdateCommand,
            apply_update,
            addressed=Addressed(
                find=_behind,
                missing="Every container of that app runs what its default branch holds.",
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


# Why an approval waits where GitHub would refuse its merge, and what clears it.
_UNMERGEABLE: Mapping[str, tuple[Refused, str]] = {
    "conflicts": (
        Refused("It conflicts with its base branch, so GitHub would refuse the merge."),
        "Resolve its conflict",
    ),
    "draft": (Refused("It is a draft, which GitHub does not merge."), "Mark it ready for review"),
    "review": (Refused("GitHub merges it only with an approving review."), "Review it on GitHub"),
    "blocked": (Refused("A rule of its repository blocks its merge on GitHub."), "Clear the rule on GitHub"),
}


def _unapprovable(update: AppUpdate) -> Approval | None:
    """What holds approving ``update`` back as it stands, None where nothing does."""

    if said := _unreviewed(update):
        return Approval(Refused(said), clears="Review it on GitHub")
    if update.unmergeable:
        refused, clears = _UNMERGEABLE[update.unmergeable]
        return Approval(refused, clears=clears, run=opens("Open pull request", update.url))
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


def approval_of(update: AppUpdate) -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    does = f"Merges {update.label} and applies its merge commit"
    if setups_of(update.repository, update.files or ()):
        does = f"Merges {update.label}, whose release follows its machine's setup"
    return _approval(_moved(of_pull(update.pull_request)), does, _unapprovable(update))


def held_back(items: tuple[Container, ...]) -> Refused | None:
    """Why a change to ``items`` could not be applied now, as an approval of it
    would be held back (``_approval``); None where it could."""

    return _approval(items, "").held


def apply_of(repository: str, head: str, items: tuple[Container, ...]) -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    scanned = Approval(Refused("Its commit is being scanned.", settles=True), clears="Waiting for scan", waits=True)
    return _approval(items, f"Applies {repository} at {short_commit(head)}", scanned if being_scanned(head) else None)


def _approval(items: tuple[Container, ...], does: str, refused: Approval | None = None) -> Approval:
    """Its press held back while no one playbook applies it, it is
    ``refused`` already, that playbook does not run where
    ``items`` run, a machine there waits for its setup (``setup_ahead``), or
    a run of it could not be asked (``runnable``)."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(Refused(str(refusal)), clears="Adopt its playbook", adopt=True)
    if refused is not None:
        return refused
    try:
        hosts = applied_on(manifest, items)
        if (first := next((setup for host in hosts if (setup := setup_ahead(host)).url), None)) is not None:
            after = Refused("It is released after its machine's setup is applied.", settles=first.applying)
            page = opens("Open setup", first.url)
            return Approval(after, clears="Released after the setup", run=page, waits=True)
        runnable(manifest, hosts)
    except ReleasedElsewhere as refusal:
        return Approval(Refused(str(refusal)), clears="Released by another playbook")
    except LoginRefused as refusal:
        return Approval(Refused(str(refusal)), clears="Authorize its run's login", login=True)
    except HostRefusal as refusal:
        return Approval(Refused(str(refusal)), clears="Check its playbook")
    reaches = (f"{label} {answer.short}" for label, answer in reached(items))
    return Approval(said=" ".join(map(ended, (f"{does} on {get_text_list(list(hosts), 'and')}", *reaches))))
