"""Which new heads of the playbooks' branch HQ previews by itself, and the
press that previews any other.

A preview runs the commit's own code as root on a server, so a head is
previewed with nobody asking only where every move of the branch to it, since
the last commit a run of the playbook started at, was a merge a person who may
run that playbook made or decided (``judged``). Who moved the branch is what
GitHub's own activity list says as the repository is read, never what an event
told of it. docs/Architecture.md, "Applying each head".
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import dropwhile
from typing import Annotated, Any, Final

from django.db.models import Q, QuerySet
from pydantic import Field

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import BranchMove
lazy from hq.domains.control_plane.provider_adapters.github_account import GitHubMadeAs

from .approval_subjects import Change, every_call
from .automation_manifest import REVISION_INPUT as REVISION, selects
from .command_fields import Describe, RequiredText
from .command_target import Addressed
from .effects import Effect
from .head_rejection import rejection
from .instance_rows import Place, Weighed
from .integration_specs import CapabilitySpec
from .labels import say, short_commit
from .projection import projected
from .quoted import Quoted
from .record_errors import PolicyError
from .roles import holds_now
from .security import OPERATOR_INTERFACES, Capability, Principal, consenter
lazy from .app_update_approval import COMMITS
lazy from .automation_adoption import operation_registry, scanned_files
lazy from .automation_heads import HEAD, HeadWay, applied_at, head_flow
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
    CHECK,
    NEVER_STARTED,
    RunAsked,
    RunCommand,
    command_type,
    may_run,
    request_run,
    resource_key,
    run_authority,
    run_ends,
    running,
)
lazy from .automation_sources import PLAYBOOKS, source_repository
lazy from .capabilities import Consented, consent
lazy from .linked_accounts import decided_by, github_person, merger
lazy from .playbook_about import run_preview, run_said
lazy from .resource_operations import acting_for
lazy from .web_addresses import commit_page

# What GitHub's activity list calls a pull request merged, by a person and by its merge queue.
_MERGED, _QUEUED = "pr_merge", "merge_queue_merge"
_PUSHED = ("push", "force_push")
# What of HQ's own work lands a commit on a branch.
_LANDS = (OperationRequest.Action.MERGE, OperationRequest.Action.SAVE, OperationRequest.Action.PUBLISH)
# Why it waits where that is no one move, as a fact's label and value: the list of them was refused, or
# ends or has a gap before the commit a run last started at; or none ever did.
_NOT_READ: Final = ("HQ has not read", "every merge since its last run")
_NEVER_RAN: Final = ("This playbook", "has not run before")


@dataclass(frozen=True, slots=True)
class Vouched:
    """Every move to the commit since a run last started was a merge by a person who may run the playbook."""


@dataclass(frozen=True, slots=True)
class Unread:
    """Who moved the branch to the commit is being read, or HQ's own merge has yet to say what it made."""


@dataclass(frozen=True, slots=True)
class Waits:
    """Why the commit runs nothing until a person asks for its preview, in a
    few words, and as the head's own page says it: beside who made the move
    HQ cannot vouch for, or alone where it cannot say which that is."""

    said: str
    weighed: Weighed

    @classmethod
    def at(cls, move: BranchMove, said: str) -> Waits:
        login, how = move["login"], move["how"]
        by = merger(GitHubMadeAs(login=login, because=None)).value if login else "Unknown account"
        label = "Pushed by" if how in _PUSHED else "Merged by" if how in (_MERGED, _QUEUED) else "Moved by"
        return cls(said, Weighed(label=label, said=str(by), because=said))

    @classmethod
    def unread(cls, label: str, said: str) -> Waits:
        return cls(f"{label} {said}", Weighed(label=label, said=said))


type Judged = Vouched | Unread | Waits


def judged(manifest: AdoptedProcedure, commit: str) -> Judged:
    """Whether a person who may run ``manifest`` moved the branch to
    ``commit``, at each move since a run of it last started. A gap in the
    list, its end, and a list that was refused each leave it to wait."""

    if (source := source_repository()) is None:
        return Waits.unread(*_NOT_READ)
    read = source.record
    if source.answered and commit == source.head.get("sha") != read.head.get("sha"):
        return Unread()
    moves = tuple(dropwhile(lambda move: move["after"] != commit, read.moves or ()))
    ran, at = _started_at(manifest, (commit, *(move["before"] for move in moves))), commit
    for move in moves:
        if at in ran or move["after"] != at:
            break
        if why := _unvouched(move, run_authority(manifest.effect)):
            return Unread() if move["how"] == _MERGED and _landing() else Waits.at(move, why)
        at = move["before"]
    if at in ran:
        return Vouched()
    return Waits.unread(*(_NOT_READ if _started(manifest).exists() else _NEVER_RAN))


def _started(manifest: AdoptedProcedure) -> QuerySet[OperationRequest]:
    """Each run of ``manifest`` a worker began."""

    runs = OperationRequest.objects.filter(resource__key=resource_key(manifest.id), action=OperationRequest.Action.RUN)
    return runs.exclude(claimed_at=None)


def _started_at(manifest: AdoptedProcedure, commits: Iterable[str]) -> frozenset[str]:
    """Those of ``commits`` a worker began a run of ``manifest`` at."""

    revision = f"input__parameters__{REVISION}"
    ran = _started(manifest).filter(**{f"{revision}__in": list(commits)})
    return frozenset(map(str, ran.values_list(revision, flat=True)))


def compared(way: HeadWay) -> tuple[Weighed, ...]:
    """What the head of ``way`` changes, on its git host, which its reader
    weighs before a press: since the last commit a run of its playbook
    started at while its preview is theirs to ask, else since the last applied
    on its preview's machines, so an earlier head nobody applied is in it; the commit alone where there is none."""

    if not way.head or (source := source_repository()) is None:
        return ()
    since = _since(way)
    named = "...".join(map(short_commit, filter(None, (since, way.head))))
    page = commit_page(source.url, way.head, since=since)
    return (Weighed(label=COMMITS, said=named, each=(Place(name=named, url=page),)),) if page else ()


def _since(way: HeadWay) -> str:
    preview = way.asked[0]
    if way.held is None:
        return applied_at(way.record.key, (preview.input or {}).get("hosts") or ()) if preview is not None else ""
    at = f"input__parameters__{REVISION}"
    ran = OperationRequest.objects.filter(resource=way.record, action=OperationRequest.Action.RUN)
    started = ran.exclude(claimed_at=None).exclude(**{at: way.head}).order_by("-claimed_at")
    return str(started.values_list(at, flat=True).first() or "")


def _unvouched(move: BranchMove, authority: Capability) -> str:
    """Why HQ does not vouch for ``move``, "" where it merged a pull request
    as the GitHub account of an active person who holds ``authority`` now or as HQ's own work such a
    person decided. A push is neither, even back to a commit HQ made: what is beneath it may be anyone's."""

    if move["how"] in _PUSHED:
        return "Pushed without a pull request"
    if move["how"] != _MERGED:
        return "Merged by GitHub's merge queue" if move["how"] == _QUEUED else "No pull request merged it"
    commit = move["after"]
    landed = Q(result__status__merge_sha=commit) | Q(result__status__merged__commit=commit)
    ours = OperationRequest.objects.filter(landed | Q(result__status__put_back__commit=commit), action__in=_LANDS)
    people = [github_person(move["account"]), *(decided_by(acting_for(each)) for each in ours)]
    known = [each for each in people if each is not None]
    if any(holds_now(each, authority) for each in known):
        return ""
    if known:
        return say(t"{Quoted(known[0].get_username())} may not run this playbook")
    if not (login := move["login"]):
        return "GitHub does not say who merged it"
    # GitHub ends an app's login in brackets, which no person's holds.
    if login.endswith("[bot]"):
        return "No person in HQ decided this merge"
    return say(t"No one in HQ has connected {Quoted(f'@{login}')} on the Connection page")


def _landing() -> bool:
    """Whether the controller is at work that lands a commit, whose report says which."""

    return OperationRequest.objects.filter(action__in=_LANDS, state=OperationRequest.State.CLAIMED).exists()


def vouch(manifest: AdoptedProcedure, commit: str, acting: Principal) -> None:
    """Refuse a run of ``manifest``, a playbook HQ previews at each head, at a
    ``commit`` nobody vouches for, unless a person or the host's own shell decided this run."""

    if consenter(acting).interface in OPERATOR_INTERFACES:
        return
    found = judged(manifest, commit)
    if isinstance(found, Unread):
        raise PolicyError("HQ has yet to read who merged this commit.", settles=True)
    if not isinstance(found, Vouched):
        raise PolicyError("This commit waits for an operator to preview it.")


# ----- Which head each playbook was last previewed at, and whether one is due.

# A head's newest preview, the run that applied it, and the release of its apps after that.
type Asked = tuple[OperationRequest | None, OperationRequest | None, OperationRequest | None]


@projected
def previews() -> dict[str, tuple[OperationRequest, OperationRequest | None, OperationRequest | None]]:
    """The newest preview of each playbook at the head it last went to, the
    newest run of it that acted at that head since and the release of apps
    that run went on to, by its record's key: none of the heads before, none on
    other machines alone, and no apply that ended before it started, which changed nothing."""

    at_heads = OperationRequest.objects.filter(instance__workflow=HEAD.name, **{f"input__{CHECK}": True})
    # In that order the last of each playbook's is its newest.
    newest = dict(at_heads.order_by("instance__opened_at", "created_at").values_list("resource", "pk"))
    runs = OperationRequest.objects.select_related("resource", "approval", "instance")
    found = {each.instance.key: each for each in runs.filter(pk__in=newest.values()) if each.instance}
    at_them = runs.filter(instance__workflow=HEAD.name)
    acted = at_them.filter(instance__key__in=found).exclude(input__has_key=CHECK).order_by("created_at")
    own = acted.filter(resource__in=[each.resource_id for each in found.values()])
    applies = {
        each.instance.key: each
        for each in own.exclude(NEVER_STARTED)
        if each.instance
        and (preview := found[each.instance.key]).created_at < each.created_at
        and ran_on(each.input, preview.input["hosts"])
    }
    # What follows an apply in its instance is the release: of another playbook, whether or not it started.
    after = acted.filter(instance__key__in=applies, action=OperationRequest.Action.RUN) if applies else ()
    releases = {
        each.instance.key: each
        for each in after
        if each.instance
        and each.resource_id != found[each.instance.key].resource_id
        and each.created_at > applies[each.instance.key].created_at
    }
    return {each.resource.key: (each, applies.get(at), releases.get(at)) for at, each in found.items() if each.resource}


def began(preview: OperationRequest) -> bool:
    """Whether a run that acts at the head of ``preview``, on its machines, began after it and did not fail."""

    states = (OperationRequest.State.CLAIMED, OperationRequest.State.SUCCEEDED)
    at = {"instance__workflow": HEAD.name, "instance__key": preview.instance.key} if preview.instance else {}
    since = OperationRequest.objects.filter(**at, resource=preview.resource_id, created_at__gt=preview.created_at)
    began = since.filter(state__in=states).exclude(input__has_key=CHECK).values_list("input", flat=True)
    return any(ran_on(asked, preview.input["hosts"]) for asked in began)


def ran_on(asked: Mapping[str, Any], hosts: Collection[str]) -> bool:
    """Whether the run ``asked`` for ran on each of ``hosts``."""

    return set(hosts) <= set(asked["hosts"])


def previewed(key: str) -> tuple[str, str]:
    """The head the newest preview of the playbook whose record is ``key``
    ran at, and the playbook's revision it ran as; both "" before any."""

    preview, *_ = previews().get(key, (None,))
    ran = (preview.input or {}) if preview is not None else {}
    return str((ran.get("parameters") or {}).get(REVISION, "")), str(ran.get("revision", ""))


def changes(manifest: AdoptedProcedure, before: Mapping[str, str], after: Mapping[str, str]) -> bool:
    """Whether a path of ``manifest`` differs between two scans' files (``scanned_files``)."""

    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    return any(selects(manifest.paths, path) for path in changed)


def due(manifest: AdoptedProcedure, head: str) -> bool:
    """Whether ``head`` changes a path of ``manifest`` since the head it was
    last previewed at, as the scans of the two read them, or the playbook
    was adopted anew since its preview of ``head``, which nothing applied:
    one preview for each head and each revision of its playbook. A head not
    yet scanned waits for its scan; one with no preview or scan before it is due."""

    since, revision = previewed(key := resource_key(manifest.id))
    if since == head:
        preview = previews()[key][0]
        return revision != manifest.revision and not began(preview) and rejection(preview) is None
    after = scanned_files(head)
    if after is None:
        return False
    before = scanned_files(since) if since else None
    return before is None or changes(manifest, before, after)


PREVIEW = "automation.preview.start"


@dataclass(frozen=True, slots=True)
class PreviewHeadCommand:
    """The playbook and the commit to preview it at."""

    operation: Annotated[RequiredText, Describe(api="The playbook to preview, by its id.")]
    revision: Annotated[
        str,
        Field(pattern=r"^[0-9a-f]{40}$"),
        Describe(api="The commit that waits for its preview: the one at the head of the playbooks' branch."),
    ]


def _waiting(named: Mapping[str, Any]) -> HeadWay | None:
    """The way of the head ``named`` names, None where that waits for no preview and none of it failed."""

    record = ManagedResource.objects.filter(key=resource_key(str(named.get("operation", "")))).first()
    way = HeadWay(record) if record is not None else None
    if way is None or way.head != named.get("revision"):
        return None
    return way if way.held is not None or way.unpreviewed else None


def _check(manifest: AdoptedProcedure, commit: str) -> RunCommand:
    parameters = manifest.input_type.model_validate({REVISION: commit})
    return command_type(manifest)(hosts=manifest.hosts, parameters=parameters, check=True)


def _previewed(command: PreviewHeadCommand | None, way: HeadWay) -> Change | None:
    """The preview of ``way``'s head, filed on that way."""

    if (manifest := way.manifest) is None:
        return None
    change = running(manifest, _check(manifest, way.head) if command is not None else None, manifest.hosts)
    return replace(change, flow=head_flow(manifest, change.read)) if change is not None else None


def preview_head(command: PreviewHeadCommand, *, consented: Consented, change: Change) -> RunAsked:
    """Queue the preview of a head that waited for one, or whose last failed."""

    manifest = operation_registry()[command.operation]
    may_run(manifest, consent(consented).principal)
    return request_run(manifest, _check(manifest, command.revision), consented=consented, change=change)


def spec() -> CapabilitySpec:
    return CapabilitySpec(
        PREVIEW,
        "Preview a commit HQ does not preview by itself, since it cannot tell that an operator merged it, "
        "or one whose preview failed. "
        "The preview runs the commit's own code on the playbook's machines.",
        Effect.INFRASTRUCTURE_CHANGE,
        Capability.MANAGE_INFRASTRUCTURE,
        PreviewHeadCommand,
        preview_head,
        addressed=Addressed(find=_waiting, missing="That commit waits for no preview.", by=("operation", "revision")),
        change=_previewed,
        waits=every_call,
        shown=run_preview,
        said=run_said,
        ends=run_ends,
        execution_notes=(
            "Refuse one whose playbook you may not run.",
            "Queue its playbook in check mode at the commit, as you, on the machines it names.",
        ),
        label="Preview commit",
        verb="Preview",
        wants="preview a merged commit",
        reached_from="jobs:list",
        home=PLAYBOOKS,
    )
