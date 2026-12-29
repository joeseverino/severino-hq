"""Which new heads of the playbooks' branch HQ previews by itself, and the
press that previews any other.

A preview runs the commit's own code as root on a server, so a head is
previewed with nobody asking only where every move of the branch to it, since
the last commit a run of the playbook started at, was a merge a person who may
run that playbook made or decided (``judged``). Who moved the branch is what
GitHub's own activity list says as the repository is read, never what an event
told of it. docs/Architecture.md, "Applying each head".
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from itertools import dropwhile
from typing import Annotated, Any

from django.db.models import Q
from pydantic import Field

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import BranchMove
lazy from hq.domains.control_plane.provider_adapters.github_account import GitHubMadeAs

from .approval_subjects import Change, every_call
from .automation_manifest import REVISION_INPUT as REVISION
from .command_fields import Describe, RequiredText
from .command_target import Addressed
from .effects import Effect
from .integration_specs import CapabilitySpec
from .labels import short_commit
from .record_errors import PolicyError
from .roles import holds_now
from .security import OPERATOR_INTERFACES, Capability, Principal, consenter
from .tables import Fact
lazy from .app_update_approval import COMMITS
lazy from .automation_adoption import operation_registry
lazy from .automation_heads import HeadWay, applied_at, head_flow
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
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
lazy from .instance_rows import Place, Weighed
lazy from .linked_accounts import decided_by, github_person, merger
lazy from .playbook_about import run_preview, run_said
lazy from .resource_operations import acting_for
lazy from .web_addresses import commit_page

# What GitHub's activity list calls a pull request merged.
_MERGED = "pr_merge"
# What of HQ's own work lands a commit on a branch.
_LANDS = (OperationRequest.Action.MERGE, OperationRequest.Action.SAVE, OperationRequest.Action.PUBLISH)
_NOT_READ = "HQ has not read who merged it"


@dataclass(frozen=True, slots=True)
class Vouched:
    """Every move to the commit since a run last started was a merge by a person who may run the playbook."""


@dataclass(frozen=True, slots=True)
class Unread:
    """Who moved the branch to the commit is being read, or HQ's own merge has yet to say what it made."""


@dataclass(frozen=True, slots=True)
class Waits:
    """The newest move HQ cannot vouch for, None where it cannot say which:
    the commit runs nothing until a person asks for its preview."""

    move: BranchMove | None = None

    @property
    def merged(self) -> bool:
        return self.move is not None and self.move["how"] == _MERGED

    @property
    def said(self) -> str:
        """Why it waits, "" where who merged it says so (``by``)."""

        if self.move is None or not self.move["login"]:
            return _NOT_READ
        return "" if self.merged else "Pushed without a pull request"

    @property
    def by(self) -> Fact:
        """Who made it, as each page names whoever merges a change."""

        login = self.move["login"] if self.move is not None else ""
        made = GitHubMadeAs(login=login, because=None) if login else None
        return merger(made, label="Merged by" if self.merged else "Pushed by")


type Judged = Vouched | Unread | Waits


def judged(manifest: AdoptedProcedure, commit: str) -> Judged:
    """Whether a person who may run ``manifest`` moved the branch to
    ``commit``, at each move since a run of it last started. A gap in the
    list, its end, and a list that was refused each leave it to wait."""

    if (source := source_repository()) is None:
        return Waits()
    read = source.record
    if source.answered and commit == source.head.get("sha") != read.head.get("sha"):
        return Unread()
    moves = tuple(dropwhile(lambda move: move["after"] != commit, read.moves or ()))
    ran, at = _started_at(manifest, (commit, *(move["before"] for move in moves))), commit
    for move in moves:
        if at in ran or move["after"] != at:
            break
        if not _by_a_person(move, run_authority(manifest.effect)):
            return Unread() if move["how"] == _MERGED and _landing() else Waits(move)
        at = move["before"]
    return Vouched() if at in ran else Waits()


def _started_at(manifest: AdoptedProcedure, commits: Iterable[str]) -> frozenset[str]:
    """Those of ``commits`` a worker began a run of ``manifest`` at."""

    revision = f"input__parameters__{REVISION}"
    began = OperationRequest.objects.filter(resource__key=resource_key(manifest.id), action=OperationRequest.Action.RUN)
    ran = began.exclude(claimed_at=None).filter(**{f"{revision}__in": list(commits)})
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


def _by_a_person(move: BranchMove, authority: Capability) -> bool:
    """Whether ``move`` merged a pull request, as the GitHub account of an
    active person who holds ``authority`` now or as HQ's own work such a
    person decided. A push is neither, even back to a commit HQ made: what is beneath it may be anyone's."""

    if move["how"] != _MERGED:
        return False
    commit = move["after"]
    landed = Q(result__status__merge_sha=commit) | Q(result__status__merged__commit=commit)
    ours = OperationRequest.objects.filter(landed | Q(result__status__put_back__commit=commit), action__in=_LANDS)
    people = (github_person(move["account"]), *(decided_by(acting_for(each)) for each in ours))
    return any(each is not None and holds_now(each, authority) for each in people)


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
        "Preview a merged commit HQ does not preview by itself, since no person who may run its playbook merged it, "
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
