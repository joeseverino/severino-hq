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
from datetime import datetime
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
    Hold,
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
lazy from .automation_adoption import ADOPTION, adopts_said, playbook_titles
lazy from .automation_heads import setup_ahead
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import queue_run, run_title
lazy from .automation_sources import being_scanned, scan_pushed
lazy from .automation_verdict import CHANGED, runnable
lazy from .capabilities import Consented, consent
lazy from .card_items import Answer
lazy from .containers.running import Container
lazy from .display_words import Code
lazy from .entity_links import Kind, declared_link, entity_link
lazy from .findings.model import opens
lazy from .github_estate import CommitChecks, Repository, repository_for
lazy from .images import ImageRef
lazy from .infrastructure import save_carried
lazy from .instance_rows import FELL, REFUSED as REFUSES, Carried, Move, carried, handed, named_by, rows
lazy from .labels import Listed, dotted, lower_first, short_commit
lazy from .landings import Landing
lazy from .machines import served_by
lazy from .payload_words import changed_words
lazy from .playbook_reach import LoginRefused
lazy from .quoted import Quoted
lazy from .sequence_steps import Flow
lazy from .tables import Fact
lazy from .tone import Phrase
lazy from .web_addresses import commit_page, web_url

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
        then, beside = binding(manifest, applied_on(manifest, items)), releasing(items, first.files or ())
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


# Each name an apply takes down while a container restarts, and the other apps its pull releases.
DOWNTIME = "Downtime"
# The servers that load the Caddy files an approval lets through.
LOADED: Final = "Caddy files"
# What a head changes, on its git host.
COMMITS: Final = "Commits"
# Each answered by its names alone, whole.
NAMED_WHOLE: Final = (DOWNTIME, LOADED, COMMITS)
ALSO = "Also releases"
# The files of the apps it applies where their default branch moves no image.
EDITS = "Edits"
# What a setup goes on to, and the most apps it names on a machine before it counts them.
THEN_RELEASES = "Then releases"
_NAMED: Final = 3
# The setups an update changes, whose apply its release follows (``app_release_runs.setups_of``).
AFTER = "Released after"
REACHES = (AFTER, ALSO, *CARRIED.values(), EDITS, DOWNTIME)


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
    linked, beside the apps it changes, said where a release of ``items`` applies it
    ahead of its setup (``setup_ahead``), and each app HQ cannot tell of, with why."""

    ahead = set[str]().union(*(setup_ahead(normalized_hostname(item.machine.name)).commits for item in items))
    said = []
    for label in (APPLIES, UNDOES):
        changed: dict[tuple[str, str], list[str]] = {}
        for app, commits in carried.get(label, {}).items():
            for commit in commits.items():
                changed.setdefault(commit, []).append(app)
        each = tuple(
            replace(
                declared_link(subject, page),
                detail=str(dotted(get_text_list(names, "and"), "setup not applied" if page in ahead else "")),
            )
            for (page, subject), names in changed.items()
        )
        if each:
            short = counted(len(each), "commit")
            if waits := sum(page in ahead for page, _subject in changed):
                short = f"{short}, {counted(waits, 'setup not applied', 'setups not applied')}"
            said.append((CARRIED[label], Answer(short, each=each)))
    if untold := carried.get(UNKNOWN):
        apps, why = tuple(map(Quoted, untold)), dotted(*dict.fromkeys(untold.values()))
        short = apps[0] if len(apps) == 1 else counted(len(apps), "app")
        said.append((CARRIED[UNKNOWN], Answer(short, (why,), each=apps[1:] and apps)))
    return tuple(said)


def reach_fact(label: str, answer: Answer) -> Fact:
    """What an approval's card says a release reaches: each commit on a line
    of its own under their count, the apps released next at the same commits on one, each name it
    interrupts, what an adoption lets a run do over how many playbooks change, and
    any other answer as it is."""

    if label in NAMED_WHOLE and answer.each:
        return Fact(label, answer.each[0] if len(answer.each) == 1 else Listed(*answer.each))
    if label == THEN_RELEASES:
        return Fact(label, answer.each, own_row=True)
    if label == ADOPTION and answer.tone:
        return Fact(label, tuple(Phrase(str(gain), answer.tone) for gain in answer.each), answer.short)
    counted_out = label in (CARRIED[APPLIES], CARRIED[UNDOES], EDITS, ADOPTION)
    return Fact(label, answer.short, answer.each) if counted_out else Fact(label, answer)


def releasing(items: tuple[Container, ...], changes: Iterable[str] = ()) -> dict[str, Any]:
    """What a release of ``items`` at their default branch's head moves beside
    them, as a request binds it: each other app it releases (``releases_of``),
    each commit it applies (``carried_by``), each file those that move no
    image bring (``brought``), and each setup it waits for, where a pull
    request that ``changes`` files is merged first (``setups_of``)."""

    managed = managed_by(items[0]) if items else None
    hosts = sorted({normalized_hostname(item.machine.name) for item in items})
    commits = carries(hosts, head_of(managed.repository) if managed else "")
    files = sorted({path for item in items if not merged_as(item)[0] for path in brought(item).files})
    setups = setups_of(managed.repository, changes) if managed else []
    return {
        "also": releases_of(also_released(items)),
        "commits": commits,
        **({"files": files} if files else {}),
        **({SETUPS: setups} if setups else {}),
    }


def _after_said(bound: Mapping[str, Any]) -> str:
    """The setups a release ``bound`` waits for, by their playbooks' titles; "" for none."""

    titles = playbook_titles()
    return Quoted(get_text_list([run_title(setup, titles) for setup in bound.get(SETUPS) or ()], "and"))


def beside_said(items: tuple[Container, ...], bound: Mapping[str, Any]) -> str:
    """What a press that moves ``items`` moves beside them, as it is ``bound``
    (``releasing``), in its one line; "" for nothing."""

    also = f"also releases {get_text_list(list(bound['also']), 'and')}" if bound.get("also") else ""
    carried = bound.get("commits") or {}
    said = carried_said(carried, items)
    commits = (lower_first(f"{label} {answer.short}") for label, answer in said if label != CARRIED[UNKNOWN])
    after = f"released after {_after_said(bound)}" if bound.get(SETUPS) else ""
    return str(dotted(after, also, *commits, "some commits unknown" if carried.get(UNKNOWN) else ""))


def reached(
    items: tuple[Container, ...], bound: Mapping[str, Any] | None = None, *, edits: Iterable[str] = ()
) -> tuple[tuple[str, Answer], ...]:
    """What a run that applies ``items`` does beside moving them, by its label
    (``REACHES``), the one rule every place it is pressed says it by: the
    setups it waits for, the other apps it releases, the commits it applies and the files they change, as a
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
        *(((AFTER, Answer(_after_said(bound))),) if bound.get(SETUPS) else ()),
        *(((ALSO, Answer(Quoted(get_text_list(released, "and")))),) if released else ()),
        *carried_said(bound.get("commits") or {}, items),
        *(((EDITS, Answer(counted(len(files), "file"), each=files)),) if files else ()),
        *interrupts((*items, *others)),
    )


def _placed(apps: Mapping[str, list[str]]) -> Quoted:
    """The apps on each machine, by its name, in words."""

    return Quoted(get_text_list([f"{get_text_list(names, 'and')} on {host}" for host, names in apps.items()], "and"))


def release_said(release: Mapping[str, Any]) -> tuple[tuple[str, Answer], ...]:
    """The release after a setup, as ``release_of`` binds it: its apps on each
    machine, those it moves by the same commits, or HQ cannot tell of for one
    reason, on one line beside them, and each name it interrupts."""

    commits = release.get("commits") or {}
    if not commits:
        return ()
    releases = {
        host: {app for label in (APPLIES, UNKNOWN) for app in each.get(label, ())} for host, each in commits.items()
    }
    places = {
        host: sorted(apps) if len(apps) <= _NAMED else [counted(len(apps), "app")] for host, apps in releases.items()
    }
    alike: dict[tuple[str, Any], dict[str, list[str]]] = {}
    for host, each in commits.items():
        for label in CARRIED:
            for app, found in each.get(label, {}).items():
                why = found if label == UNKNOWN else tuple(found.items())
                alike.setdefault((label, why), {}).setdefault(host, []).append(app.removesuffix(f" on {host}"))
    lines = tuple(
        dotted(
            _placed(apps),
            lower_first(CARRIED[label]) if label == UNDOES else None,
            *((why,) if label == UNKNOWN else (declared_link(said, page) for page, said in why)),
        )
        for (label, why), apps in alike.items()
    )
    moved = [
        item
        for item, managed in managed_containers()
        if managed.app in releases.get(normalized_hostname(item.machine.name), ())
    ]
    return ((THEN_RELEASES, Answer(_placed(places), each=lines)), *interrupts(moved))


def applies_said(
    commits: Mapping[str, Any], release: Mapping[str, Any], adopts: Mapping[str, Any], loads: Iterable[str]
) -> tuple[tuple[str, Answer], ...]:
    """What applying a head does beside what its preview lists, as its
    approval binds each: the commits it applies, the release it goes on to,
    each Caddyfile a server ``loads`` then (``WithSetup``) and what it
    adopts, which leads where that lets a run do more."""

    adopted = adopts_said(adopts)
    servers = [each.partition(" ")[0] for each in loads]
    files = _named_whole(LOADED, Kind.MACHINE, servers, counted(len(servers), "server"))
    then = (*carried_said(commits), *release_said(release), *files)
    return (*adopted, *then) if any(answer.tone for _label, answer in adopted) else (*then, *adopted)


def _named_whole(label: str, kind: Kind, names: list[str], many: str) -> tuple[tuple[str, Answer], ...]:
    """``label`` answered by the pages of ``names``, in a line by the only one or how ``many``; nothing for none."""

    if not names:
        return ()
    said = Quoted(names[0]) if len(names) == 1 else many
    return ((label, Answer(said, each=tuple(entity_link(kind, name) for name in names))),)


def interrupts(items: Iterable[Container]) -> tuple[tuple[str, Answer], ...]:
    """Each name ``items`` answer for, which their restart takes down."""

    serving, found = served_by(), set[str]()
    for item in items:
        if held := serving.get((item.machine.name, item.running.name)):
            found.update(held.names, *(names for _does, names in held.through))
    return _named_whole(DOWNTIME, Kind.SERVICE, sorted(found), counted(len(found), "name"))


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
        label="Will change",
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

    return next((sha for each in _merges(row) if (sha := made_by(each))), "")


def made_by(merge: OperationRequest) -> str:
    """The commit ``merge`` made, "" before it did and for any other work."""

    return str(((merge.result or {}).get("status") or {}).get("merge_sha") or "")


def moves_in(row: WorkflowInstance) -> tuple[Move, ...]:
    """What the update ``row`` is moves, as it was asked: a build by the
    commit its merge made, once it made one, which is what its host applies."""

    made = short_commit(made_in(row)) if made_in(row) else ""
    moves = carried(row).moves
    return tuple(each if each.pin or not made else each.model_copy(update={"after": made}) for each in moves)


def landing(work: OperationRequest) -> Landing:
    """What a merge says in git: what the update it lands moves."""

    return Landing(moves_in(work.instance) if work.instance is not None else ())


@transaction.atomic
def approve_update(
    command: ApproveUpdateCommand, *, consented: Consented, current: tuple[AppUpdate, ...]
) -> OperationAsked:
    """Merge the update's pull request at the head reviewed, handing on the
    run that applies the merge where the app runs once GitHub made it."""

    items = _moved(current)
    if (repeated := _at_work(items)) is not None:
        return repeated
    hands = applies_on(items, current[0].files or (), consented=consented)
    save = partial(save_carried, principal=consent(consented).principal)
    pull, carries, flow = _merging(current, command.head_sha, hands, save)
    return request_step(pull, OperationRequest.Action.MERGE, consented=consented, carries=carries, flow=flow)


def _merging(
    updates: tuple[AppUpdate, ...], head: str, hands: Mapping[str, Any], save: Callable[..., object]
) -> tuple[ManagedResource, dict[str, Any], Flow]:
    """The merge of ``updates`` at ``head``: the pull request's record at
    that head, written by ``save``, what it carries, and the instance it is a
    step of, handed what follows it (``applies_on``)."""

    repository, number, pull_request = updates[0].repository, updates[0].number, updates[0].pull_request
    spec = {"repository": repository, "number": number, "head_sha": head}
    pull, _ = declare_one(PULL_REQUEST_KIND, spec, save)
    row = opened_in(rows_naming(updates[0]), updates[0])
    flow = SEQUENCE.flow(row.key if row is not None else pull_request, hands=hands)
    return pull, {"head_sha": head}, flow


def passed(
    found: tuple[str, CommitChecks] | None, *, head: str, repository: Repository | None, since: datetime | None
) -> bool:
    """Whether every check of the pull request HQ opened at ``head`` passed,
    ``found`` as its head and that one's checks; refused once it was closed or
    its branch moved, as only a reading of ``repository`` taken after ``since`` says."""

    if found is None or found[0] != head:
        read_at = repository.observed_at if repository is not None else None
        if read_at is None or since is None or read_at < since:
            return False
        raise PolicyError("Its branch has a newer commit." if found else "Its pull request is closed.")
    return found[1].state == "success"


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
    found = (updates[0].head, updates[0].checks) if updates else None
    repository = repository_for(names.get("repository", ""))
    if not passed(found, head=head, repository=repository, since=asked.completed_at):
        # The press is carried through one conclusion of its checks: a failure ends it, never resumed on a pass.
        failing = found[1].failing if found is not None and found[0] == head else ()
        return {REFUSES: ended(f"Its checks failed: {get_text_list(failing, 'and')}"), FELL: True} if failing else {}
    if _at_work(_moved(updates)) is not None:
        return {}
    for update in updates:
        # The one file HQ committed, and nothing beside it.
        if not update.whole or update.files != (fixed.get("path"),):
            raise PolicyError("Its branch has other changes. Review it on GitHub.")
        if reason := _unreviewed(update):
            raise PolicyError(reason)
    if setups_of(updates[0].repository, updates[0].files or ()) != fixed.get(SETUPS, []):
        raise PolicyError(CHANGED)
    runnable(*still_approved(asked, head_of(updates[0].repository)))
    acting = acting_for(asked)
    save = partial(save_carried, principal=acting)
    with own_operation(asked, operation=APPROVE, principal=acting):
        pull, carries, flow = _merging(updates, head, fixed, save)
    once = f"fix:{asked.pk}:{head}"
    merge = queue_carried(pull, OperationRequest.Action.MERGE, asked=asked, once=once, carries=carries, flow=flow)
    return {"merge": str(merge.pk)}


def applies_on(items: tuple[Container, ...], changes: Iterable[str], *, consented: Consented) -> dict[str, Any]:
    """The playbook that would apply a pull request that ``changes`` files of
    ``items``, the machines it runs on, the commits it applies there and each
    setup it waits for, as a press fixes them for the steps after it
    (``merge_fix``, ``apply_merged``)."""

    manifest, managed = applier_for(consented), managed_by(items[0]) if items else None
    hosts = applied_on(manifest, items)
    repository = managed.repository if managed else ""
    commits, setups = named_on(hosts, head_of(repository)), setups_of(repository, changes)
    return {**binding(manifest, hosts), "commits": commits, SETUPS: setups}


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
        raise PolicyError("No machine runs this app.")
    if not all(manifest.admits(MACHINE_KIND, host) for host in hosts):
        raise PolicyError("Its playbook does not run on every machine the app runs on.")
    releases = pulls().releases
    for item in items:
        host, managed = normalized_hostname(item.machine.name), managed_by(item)
        if managed is not None and managed.app not in releases.get(host, (managed.app,)):
            raise ReleasedElsewhere("Another playbook releases it.")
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
        raise StaleRecord("Its repository is no longer read. Reload and try again.")
    head, then, beside = head_of(managed.repository), None, {}
    if command is not None and head != command.head_sha:
        raise StaleRecord("It changed since you opened it. Reload and try again.")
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
    page = f"{normalized_hostname(item.machine.name)} {APPLIES} {managed.app} {commit_page(held.url, commit)}"
    return bool(commit) and page in under_way()


def apply_merged(merge: OperationRequest) -> dict[str, str]:
    """Queue the run that applies the commit a merge made, once it landed, but
    where that commit changes a setup, which goes on to it (``after_setup``)."""

    if merge.state != OperationRequest.State.SUCCEEDED:
        return {}
    # GitHub is read again now, so the pull request reads merged before its apply ends.
    cadence.ask(reads=REPOSITORY_KINDS, subject=named_by(merge).get("repository", ""))
    if handed(merge).get(SETUPS):
        scan_pushed(named_by(merge).get("repository", ""), made_by(merge))
        return {}
    return release_merged(merge)


def release_merged(merge: OperationRequest) -> dict[str, str]:
    """Queue the release ``merge`` hands on, at the commit it made."""

    # GitHub's sha is the one value the approval did not fix.
    sha = made_by(merge)
    # What landed before the merge, since GitHub squashes it onto the branch as it stands.
    onto = str(((merge.result or {}).get("status") or {}).get("onto") or "")
    once = f"{handed(merge).get('operation', '')}:{sha}"
    return release_after(merge, sha, once=once, onto=onto)


# What each command that ends in a run of that playbook asks of its caller.
RUNS_ITS_PLAYBOOK = "Refuse unless you may run the one adopted playbook that applies app updates."
# What each that merges first does where the merge changes a setup (``setups_of``).
WAITS_FOR_SETUP = (
    "Where the pull request changes a file the apps' setup playbook reads, this waits until that playbook is "
    "applied, which is approved on its own, or its preview finds nothing to change."
)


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
                    "Merge at that head, then run the playbook at the merge commit on the machines the app runs on, "
                    f"each as you. {WAITS_FOR_SETUP}"
                ),
            ),
            label="Approve update",
            verb="Approve",
            wants="merge and apply an app update",
            tools=("github_app",),
            lands=True,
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
        return worded("Not opened by HQ. Review it on GitHub.")
    if not update.onto_default:
        return worded("It does not merge into the default branch. Review it on GitHub.")
    if not update.whole:
        return worded("Its changed files were not all read. Review it on GitHub.")
    if not update.within_apps:
        return worded("It changes files outside the apps it updates. Review it on GitHub.")
    if not update.readable:
        return worded("Its images were not read. Review it on GitHub.")
    return worded("")


# Why an approval waits where GitHub would refuse its merge, and what clears it, by its ``Hold``.
_UNMERGEABLE: Mapping[str, tuple[Refused, str]] = {
    "conflicts": (Refused("It has merge conflicts."), "Resolve its conflicts"),
    "draft": (Refused("It is a draft."), "Mark it ready for review"),
    "review": (Refused("It needs an approving review."), "Review it on GitHub"),
    "blocked": (Refused("A repository rule blocks its merge."), "Clear the rule on GitHub"),
}


def _unapprovable(update: AppUpdate) -> Approval | None:
    """What holds approving ``update`` back as it stands, None where nothing does."""

    if said := _unreviewed(update):
        return Approval(Refused(said), clears="Review it on GitHub", stands=Hold.REVIEW)
    if update.unmergeable:
        refused, clears = _UNMERGEABLE[update.unmergeable]
        return Approval(
            refused, clears=clears, stands=Hold[update.unmergeable.upper()], run=opens("Open pull request", update.url)
        )
    if (checks := update.checks.state) == "pending":
        running = Refused("Its checks are running.", settles=True)
        return Approval(running, clears="Wait for its checks")
    if checks != "success":
        failed = update.checks_said.run
        # A refusal that waits on someone outside clears once a newer head passes, with nothing to open now.
        if (known := update.checks_said.refused) is not None and known.waits:
            return Approval(Refused(known.waits, settles=True), clears=known.waits.removesuffix("."), stands=Hold.FIX)
        return Approval(
            Refused("Its checks are not passing."),
            clears="Open its checks",
            run=opens("Open failing check", failed) if failed else None,
        )
    return None


# Why GitHub refused a merge (``github.GitHubMergeRefusal``), as the update says it.
REFUSED = {
    "head_moved": ("Merge refused", "Its branch changed after the approval"),
    "not_mergeable": ("Merge refused", "GitHub cannot merge it"),
    "checks_failing": ("Merge refused", "Its checks failed"),
    "checks_pending": ("Merge blocked", "Its checks have not finished"),
    "not_planned": ("Merge refused", "Its repository is not opted in to dependency updates"),
    "not_installed": ("Merge refused", "HQ's GitHub App is not installed on its repository"),
    "from_fork": ("Merge refused", "It comes from a fork"),
    "not_default_branch": ("Merge refused", "It does not merge into the default branch"),
}


def approval_of(update: AppUpdate) -> Approval:
    """How approving ``update`` stands now. The applier is resolved as the
    approval resolves it (``applier``), so no surface offers a press it refuses."""

    items = _moved(of_pull(update.pull_request))
    return _approval(items, f"Merges {update.label} and applies it", _unapprovable(update), changes=update.files or ())


def held_back(items: tuple[Container, ...]) -> Refused | None:
    """Why a change to ``items`` could not be applied now, as an approval of it
    would be held back (``_approval``); None where it could."""

    return _approval(items, "").held


def apply_of(repository: str, head: str, items: tuple[Container, ...]) -> Approval:
    """How applying ``repository``'s default branch at ``head`` where ``items`` run stands now."""

    scanned = Approval(Refused("Its commit is being scanned.", settles=True), stands=Hold.SCAN)
    return _approval(items, f"Applies {repository} at {short_commit(head)}", scanned if being_scanned(head) else None)


def _approval(
    items: tuple[Container, ...], does: str, refused: Approval | None = None, *, changes: Iterable[str] = ()
) -> Approval:
    """What it does, a pull request that ``changes`` files merged first, and its press held back while no one playbook applies it, it is
    ``refused`` already, that playbook does not run where
    ``items`` run, a machine there waits for its setup (``setup_ahead``), or
    a run of it could not be asked (``runnable``)."""

    try:
        manifest = applier()
    except PolicyError as refusal:
        return Approval(Refused(str(refusal)), clears="Adopt its playbook", stands=Hold.PLAYBOOK)
    if refused is not None:
        return refused
    try:
        hosts = applied_on(manifest, items)
        if (first := next((setup for host in hosts if (setup := setup_ahead(host)).url), None)) is not None:
            after = Refused("Apply its machine's setup first.", settles=first.applying)
            page = opens("Open setup", first.url)
            return Approval(after, run=page, stands=Hold.SETUP)
        runnable(manifest, hosts)
    except ReleasedElsewhere as refusal:
        return Approval(Refused(str(refusal)), clears="Open its playbook", stands=Hold.ELSEWHERE)
    except LoginRefused as refusal:
        return Approval(Refused(str(refusal)), clears="Authorize its run's login", stands=Hold.LOGIN)
    except HostRefusal as refusal:
        return Approval(Refused(str(refusal)), clears="Check its playbook", stands=Hold.CANNOT_RUN)
    reaches = (f"{label}: {answer.short}" for label, answer in reached(items, releasing(items, changes)))
    return Approval(said=" ".join(map(ended, (f"{does} on {get_text_list(list(hosts), 'and')}", *reaches))))
