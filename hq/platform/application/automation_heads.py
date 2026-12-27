"""A playbook whose sidecar says ``previews_head`` is previewed at each new head
of its repository's default branch, declared as a sequence (``HEAD``): the
preview HQ asks for itself on the machines the playbook names, with the head as
its revision; your approval, once that preview shows a change; the run that applies it
(``automation_runs.apply_preview``); and, once that succeeds, the release of
the apps its commit changes (``app_release_runs.after_setup``). As Argo CD diffs
each commit and waits for a sync, a merge reaches its machines only through a press. Each step is
read from the runs filed under the playbook's record: docs/Architecture.md,
"Applying each head".
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property, reduce
from operator import or_
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import ManagedResource, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane.observations.github import HISTORY_KEPT
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import hqs_own

from .app_release_runs import after_setup, carries, named_on, release_of, released_since, sets_up_apps
from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .automation_manifest import REVISION_INPUT as REVISION, selects
from .automation_runs import APPLY as APPLY_PRESS
from .automation_sources import commits_between, source_head, subject_of, waiting_changes
from .findings.steps import Do, Yours
from .host_recap import Changes, InSync, NotTold
from .instance_rows import did_again
from .labels import say
from .projection import projected, read_once
from .quoted import Quoted
from .security import internal_principal
from .sequence_steps import PERSON, Flow
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec, Then
from .titled import Titled
lazy from . import automation_adoption
lazy from .action_links import Press
lazy from .app_releases import APPLIES
lazy from .app_update_approval import carried_said, release_said
lazy from .automation_adoption import operation_registry, scanned_files
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
    CHECK,
    NEVER_STARTED,
    manifest_of,
    queue_own,
    resource_key,
    run_title,
)
lazy from .automation_verdict import OUTDATED, outdated, told
lazy from .github_estate import repositories
lazy from .instance_rows import Carried, Weighed, handed, refusal, replacing
lazy from .instances import flow_of
lazy from .problems import grouped
lazy from .work_runs import run_url, standings

# HQ's own ask for the previews of a new head.
PREVIEW_HEAD = Titled("automation.head.preview", "Previewed a new head")


@dataclass(frozen=True)
class HeadWay:
    """A playbook's record, and its way to its machines at the head HQ last read."""

    record: ManagedResource

    @property
    def filed(self) -> str:
        """The key its work at its head is filed under."""

        return _at(self.record.key, self.head)

    @cached_property
    def manifest(self) -> AdoptedProcedure | None:
        found = manifest_of(self.record.spec)
        return found if found is not None and found.previews_head else None

    @cached_property
    def head(self) -> str:
        """The head its newest preview ran at, else the head of its
        repository's default branch; "" for a playbook that previews none.
        A head that changes none of its paths is never previewed, so the
        one previewed before it still stands for it."""

        if not self.manifest:
            return ""
        return _previewed(self.record.key)[0] or read_once("automation_heads.head", source_head)

    @property
    def asked(self) -> Asked:
        """Its newest preview, the newest run that acted at its head since,
        each however asked, and the release that run went on to."""

        return _previews().get(self.record.key, (None, None, None))

    @cached_property
    def stands(self) -> tuple[Standing | None, ...]:
        """How its preview, its apply and its release stand, read once for every step."""

        found = iter(standings(each for each in self.asked if each is not None))
        return tuple(next(found) if each is not None else None for each in self.asked)

    @cached_property
    def release(self) -> Mapping[str, Any]:
        """What its apply goes on to release, {} for nothing: as its approval
        named it once applied, else as it stands now (``release_of``)."""

        if (apply := self.asked[1]) is not None:
            return handed(apply)
        manifest = None if isinstance(self.told, InSync) else self.manifest
        return release_of(manifest, self.head) if manifest is not None and self.head else {}

    @cached_property
    def commits(self) -> Mapping[str, Any]:
        """The commits its apply brings to its preview's machines or takes
        back there, as its approval binds them; {} until that passed with something to apply."""

        preview, manifest = self.asked[0], self.manifest
        if preview is None or manifest is None or not isinstance(self.told, Changes | NotTold):
            return {}
        return commits_applied(manifest, self.head, (preview.input or {}).get("hosts") or ())

    @cached_property
    def outdated(self) -> bool:
        """Whether its preview is no longer its playbook's (``outdated``)."""

        preview = self.asked[0]
        return preview is not None and outdated(preview.input or {})

    @cached_property
    def told(self) -> InSync | Changes | NotTold | None:
        """What its preview says would change, None until one of its playbook as adopted now passed."""

        preview, standing = self.asked[0], self.stands[0]
        if preview is None or standing is None or standing.state != DONE or self.outdated:
            return None
        return told(preview)

    @property
    def press(self) -> Press | None:
        """The press that applies its head: of its newest preview."""

        if (preview := self.asked[0]) is None:
            return None
        named = {"operation_id": str(preview.pk)}
        return Press(APPLY_PRESS, named, sends=named)

    @property
    def playbook(self) -> str:
        """What its steps run."""

        return Quoted(_playbook(self.record))


def _preview(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview = way.asked[0]
    if preview is None:
        return Read(Standing(IDLE))
    if way.outdated:
        return Read(Standing(IDLE, OUTDATED, url=run_url(str(preview.pk))))
    standing = way.stands[0] or Standing(IDLE)
    match way.told:
        case None:
            return Read(standing)
        case InSync():
            return Read(replace(standing, note="", word="In sync"))
        case Changes() | NotTold():
            return Read(replace(standing, note=way.playbook, word="Passed"))


def _approve(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview, apply, _release = way.asked
    if preview is None or way.told is None:
        return Read(Standing(IDLE))
    if isinstance(way.told, InSync):
        return Read(Standing(DONE, word="Nothing to approve", ended=preview.completed_at))
    if apply is not None:
        return Read.approved(apply)
    # Its preview's page shows what would change, or all it left, beside the press that applies it.
    return Read(Standing(IDLE, way.told.said, url=run_url(str(preview.pk))), yours=True)


def _apply(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    apply = way.stands[1]
    if apply is not None:
        return Read(replace(apply, note=apply.note or way.playbook))
    if way.stands[0] is None or not isinstance(way.told, InSync):
        return Read(Standing(IDLE))
    return Read(Standing(DONE, word="Nothing to apply", ended=way.stands[0].ended))


def _release(way: HeadWay) -> Read | None:
    if not way.release:
        return None
    _ran, apply, release = way.asked
    stands = way.stands[2] or refusal(apply) or Standing(IDLE)
    if apply is not None and stands.state == FAILED and (since := released_since(apply, way.head)) is not None:
        (stands,) = standings((since,))
        return Read(stands, instead=str(release.pk) if release is not None else "")
    return Read(stands)


def _carries(way: HeadWay) -> Carried | None:
    """What its reader weighs before they approve it: the commits its apply
    brings and the release it goes on to, kept as approved once applied."""

    if way.asked[1] is not None:
        return None
    said = (*carried_said(way.commits), *release_said(way.release))
    return Carried(weighed=tuple(Weighed.of(label, answer) for label, answer in said))


def _about(way: HeadWay) -> str:
    """The commit it brings (``brings``), else its playbook."""

    preview, manifest = way.asked[0], way.manifest
    named = brings(manifest, preview.input or {}, before=preview.created_at) if preview is not None else ""
    return named or Quoted(subject_of(way.head)) or way.playbook


def _playbook(record: ManagedResource) -> str:
    return run_title(str((record.spec or {}).get("operation", "")), automation_adoption.playbook_titles())


def brings(manifest: AdoptedProcedure | None, bound: Mapping[str, Any], *, before: datetime) -> str:
    """What a run of ``manifest`` ``bound`` as its input is brings at a head:
    that commit by its subject, and how many more came with it by what had
    succeeded ``before``; "" for a playbook that previews none, or a commit HQ has not read."""

    revision = str((bound.get("parameters") or {}).get(REVISION, ""))
    if manifest is None or not manifest.previews_head or not (subject := subject_of(revision)):
        return ""
    commits = commits_applied(manifest, revision, bound.get("hosts") or (), before=before)
    rest = len(commits.get(APPLIES, {})) - 1
    return say(t"{Quoted(subject)} and {rest} more") if rest > 0 else Quoted(subject)


def _called(row: WorkflowInstance) -> str:
    run = next(iter(row.runs), None)
    if run is None or run.resource is None:
        return ""
    return brings(manifest_of(run.resource.spec), run.input or {}, before=run.created_at)


def _at(key: str, revision: str) -> str:
    return f"{key}@{revision}"


def head_flow(manifest: AdoptedProcedure, bound: Mapping[str, Any]) -> Flow | None:
    """The way a run of ``manifest`` bound as ``bound`` is a step of: its
    playbook's at the revision it runs, so each run of a playbook that
    previews each head stands on that head's way however it was asked, held
    or queued, and a newer one replaces a failed one; none for any other
    playbook. It hands on the release ``bound`` names (``release_of``)."""

    revision = (bound.get("parameters") or {}).get(REVISION)
    if not manifest.previews_head or not revision:
        return None
    release = bound.get("release") or {}
    hands = release and {**release, "commits": named_on(release["hosts"], str(revision))}
    return HEAD.flow(_at(resource_key(manifest.id), str(revision)), hands=hands)


def previewing(flow: Flow | None) -> Callable[[], None] | None:
    """What ends, once that is filed, the way ``flow``, the one a preview is about to be filed in, takes
    the place of, its playbook's at the head it last went to, where that
    failed or nobody approved it. One whose apply runs
    ends as that does. Its way is read before, while its playbook still says it."""

    if flow is None:
        return None
    preview, *_ = _previews().get(flow.key.rpartition("@")[0], (None,))
    if preview is not None and (way := preview.instance) is not None and way.key != flow.key:
        return replacing(way, HEAD.url(flow.key))
    return None


# A head's newest preview, the run that applied it, and the release of its apps after that.
type Asked = tuple[OperationRequest | None, OperationRequest | None, OperationRequest | None]


@projected
def _previews() -> dict[str, tuple[OperationRequest, OperationRequest | None, OperationRequest | None]]:
    """The newest preview of each playbook at the head it last went to, the
    newest run of it that acted at that head since and the release of apps
    that run went on to, by its record's key: none of the heads before, and
    no apply that ended before it started, which changed nothing."""

    at_heads = OperationRequest.objects.filter(instance__workflow=HEAD.name, **{f"input__{CHECK}": True})
    # In that order the last of each playbook's is its newest.
    newest = dict(at_heads.order_by("instance__opened_at", "created_at").values_list("resource", "pk"))
    runs = OperationRequest.objects.select_related("resource", "approval", "instance")
    found = {each.instance_id: each for each in runs.filter(pk__in=newest.values())}
    acted = runs.filter(instance__in=found).exclude(input__has_key=CHECK).order_by("created_at")
    own = acted.filter(resource__in=[each.resource_id for each in found.values()])
    applies = {
        each.instance_id: each
        for each in own.exclude(NEVER_STARTED)
        if each.created_at > found[each.instance_id].created_at
    }
    # What follows an apply in its instance is the release: of another playbook, whether or not it started.
    after = acted.filter(instance__in=applies, action=OperationRequest.Action.RUN) if applies else ()
    releases = {
        each.instance_id: each
        for each in after
        if each.resource_id != found[each.instance_id].resource_id
        and each.created_at > applies[each.instance_id].created_at
    }
    return {each.resource.key: (each, applies.get(at), releases.get(at)) for at, each in found.items() if each.resource}


def replaced(preview: OperationRequest) -> bool:
    """Whether ``preview`` ran at a head and is not the one its playbook's way stands on."""

    flow, record = flow_of(preview), preview.resource
    if flow is None or flow.sequence != HEAD.name or record is None:
        return False
    return _previews()[record.key][0] != preview


def commits_applied(
    manifest: AdoptedProcedure,
    revision: str,
    hosts: Collection[str],
    *,
    in_sync: bool = False,
    before: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """The commits applying ``manifest`` at ``revision`` on ``hosts`` brings
    or takes back since it last succeeded there, as an approval binds them, or,
    given ``in_sync``, since a preview last found nothing to change there;
    given ``before``, by what had succeeded then."""

    key = resource_key(manifest.id)
    if in_sync:
        return commits_between((settled_at(manifest, hosts),), revision)
    settled = (
        asked
        for at, asked in _applied().get(key, ())
        if (before is None or at < before) and set(hosts) <= set(asked["hosts"])
    )
    since = next((str(asked["parameters"].get(REVISION, "")) for asked in settled), "")
    return commits_between((since,), revision)


def settled_at(manifest: AdoptedProcedure, hosts: Collection[str]) -> str:
    """The newest commit ``manifest`` was applied at on ``hosts``, or a
    preview found nothing to change there at; "" for none."""

    ran = OperationRequest.objects.filter(
        resource__key=resource_key(manifest.id), state=OperationRequest.State.SUCCEEDED
    )
    settled = (
        str(run.input["parameters"].get(REVISION, ""))
        for run in ran.order_by("-created_at")[:HISTORY_KEPT].iterator(chunk_size=10)
        if set(hosts) <= set(run.input["hosts"]) and (CHECK not in run.input or isinstance(told(run), InSync))
    )
    return next(settled, "")


@projected
def _applied() -> Mapping[str, tuple[tuple[datetime, dict[str, Any]], ...]]:
    """When each run that applied a playbook that previews each head was
    asked, and with what, the newest ``HISTORY_KEPT`` of each first, by its
    record's key: one read for every head a page says the commits of."""

    keys = [resource_key(each.id) for each in operation_registry().values() if each.previews_head]
    ran = OperationRequest.objects.filter(state=OperationRequest.State.SUCCEEDED).exclude(input__has_key=CHECK)
    newest = [ran.filter(resource__key=key).order_by("-created_at").values("pk")[:HISTORY_KEPT] for key in keys]
    kept = ran.filter(reduce(or_, (Q(pk__in=each) for each in newest), Q(pk=None))).order_by("-created_at")
    return grouped((key, (at, asked)) for key, at, asked in kept.values_list("resource__key", "created_at", "input"))


@projected
def ahead_of_setup(host: str) -> frozenset[str]:
    """The page of each commit a release on ``host`` applies that also changes
    what the apps there stand on (``sets_up_apps``), not applied there
    yet; none HQ cannot tell of, by its scans and the applies it reads back to."""

    head = source_head()
    released = {page for each in carries((host,), head).get(APPLIES, {}).values() for page in each}
    parents = {each["sha"]: each.get("parents") for held in repositories().values() for each in held.history}
    return frozenset(
        page
        for manifest in (operation_registry().values() if released else ())
        if sets_up_apps(manifest) and manifest.admits(MACHINE_KIND, host)
        for waits in commits_applied(manifest, head, (host,), in_sync=True).get(APPLIES, {}).values()
        for page in released & waits.keys()
        for sha in [page.rpartition("/")[2]]
        if (before := scanned_files(next(iter(parents[sha] or ()), ""))) and (after := scanned_files(sha))
        if _changes(manifest, before, after)
    )


def _previewed(key: str) -> tuple[str, str]:
    """The head the newest preview of the playbook whose record is ``key``
    ran at, and the playbook's revision it ran as; both "" before any."""

    preview, *_ = _previews().get(key, (None,))
    ran = (preview.input or {}) if preview is not None else {}
    return str((ran.get("parameters") or {}).get(REVISION, "")), str(ran.get("revision", ""))


def _changes(manifest: AdoptedProcedure, before: Mapping[str, str], after: Mapping[str, str]) -> bool:
    """Whether a path of ``manifest`` differs between two scans' files (``scanned_files``)."""

    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    return any(selects(manifest.paths, path) for path in changed)


def _due(manifest: AdoptedProcedure, head: str) -> bool:
    """Whether ``head`` changes a path of ``manifest`` since the head it was
    last previewed at, as the scans of the two read them, or the playbook
    was adopted anew since its preview of ``head``: one preview for each
    head and each revision of its playbook. A head not yet scanned waits
    for its scan; one with no preview or scan before it is due."""

    since, revision = _previewed(resource_key(manifest.id))
    if since == head:
        return revision != manifest.revision
    after = scanned_files(head)
    if after is None:
        return False
    before = scanned_files(since) if since else None
    return before is None or _changes(manifest, before, after)


def preview_heads() -> None:
    """Queue, as HQ, a preview of each adopted playbook that previews each
    head, at the head of its repository's default branch, once for each head
    that changes one of its paths and each revision of the playbook it runs
    as. Called wherever one may have become due: a reading of the
    repositories or a scan is stored, or a playbook change is adopted or
    rejected. None of a playbook whose change waits for a person
    (``waiting_changes``): adopting or rejecting it would replace it."""

    head = source_head()
    if not head:
        return
    waiting = waiting_changes()
    for manifest in operation_registry().values():
        if not manifest.previews_head or manifest.id in waiting or not _due(manifest, head):
            continue
        parameters = manifest.input_type.model_validate({REVISION: head}).model_dump(mode="json")
        bound = {"operation": manifest.id, "revision": manifest.revision, "parameters": parameters}
        with hqs_own(PREVIEW_HEAD):
            queue_own(
                manifest,
                {**bound, "hosts": list(manifest.hosts), CHECK: True},
                principal=internal_principal("controller"),
                once=f"{manifest.id}:check:{head}:{manifest.revision}",
            )


WAITS = Finds(
    "head-change-waits",
    "Merged changes waiting to apply",
    remedy=Yours(
        Do("Read on its preview's page what would change, and apply it there.", label="Open preview"),
        "HQ applies a change to the machines only once you approve it.",
    ),
    clears="its apply runs, or a newer head previews with nothing to change",
    under_way="a merge to its branch changes the machines a playbook runs on once applied",
    failed="its preview, its apply or the release after it failed",
)

# HQ's sweep asks for it as it reads a new head (``preview_heads``), and a preview runs well inside this.
PREVIEW = StepSpec("Preview", _preview, HOST, waiting="Once HQ reads the new head", stalls_after=timedelta(hours=2))
APPROVE = StepSpec("Approve", _approve, PERSON, takes=APPLY_PRESS, finds=WAITS)
# Each of these two, once failed, is settled by a later run of its playbook, however asked, so its way stays open for one.
APPLY = StepSpec(
    "Apply", _apply, HOST, asked=APPLY_PRESS, then=Then(OperationRequest.Action.RUN, after_setup), retried=True
)
RELEASE = StepSpec("Release", _release, HOST, asked=APPLY, retried=True)

HEAD = SequenceSpec(
    "head_apply",
    (PREVIEW, APPROVE, APPLY, RELEASE),
    about=_about,
    record=OPERATION_KIND,
    subject=lambda filed: HeadWay(filed.record),
    # Its preview and its apply each ran at the head they name.
    stands_on=None,
    filed_as=lambda way: way.filed,
    press=lambda way: way.press,
    called=_called,
    carries=_carries,
    # A head is applied once, by whichever command asked.
    needs=lambda way, _capability: way.asked[1] is None,
    again=did_again,
    finds=WAITS,
    examples={
        # HQ's preview of the newest head failed, and a person's preview of it passed since, with nothing to change.
        "superseded": Example("head-superseded", "automation-homelab-host_apply"),
        # A head whose change to its playbook waits for a person: HQ previews it once that is decided.
        "waits": Example("head-change-waits", "automation-homelab-host_apply", PREVIEW, IDLE, APPROVE),
        # A person's passed preview of a head, its playbook adopted anew since, and HQ's preview at the playbook
        # as adopted now, passed with changes: yours to approve.
        "adopted": Example(
            "head-previewed-then-adopted", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"
        ),
        # HQ's preview passed and what it stated never reached HQ, so what would change is not known: yours to decide.
        "untold": Example("head-untold", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # Another playbook's preview at that head, waiting at once: each is approved on a row of its own.
        "beside": Example("head-untold", "automation-homelab-firewall_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # HQ's preview passed with changes, and an agent's apply of it, with the release after it, is held.
        "asked": Example("head-asked", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # HQ's preview passed with changes and ended, and the apply a person asked for from it runs.
        "applying": Example("head-applying", "automation-homelab-host_apply", APPLY, RUNNING, row="waiting"),
        # That apply done, and the release its approval named under way.
        "releasing": Example("head-releasing", "automation-homelab-host_apply", RELEASE, RUNNING, row="waiting"),
        # That release done, failed, and refused: its playbook adopted anew, a machine come to release an
        # app its approval did not name, or whoever asked barred from it, while the apply ran.
        "released": Example("head-released", "automation-homelab-host_apply", row="yours"),
        "release-failed": Example("head-release-failed", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"),
        "release-readopted": Example(
            "head-release-readopted", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"
        ),
        "release-unnamed": Example(
            "head-release-unnamed", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"
        ),
        "release-barred": Example("head-release-barred", "automation-homelab-host_apply", RELEASE, FAILED, row="yours"),
        # That failed release's commits all applied since, by hand on each machine.
        "release-settled": Example("head-release-settled", "automation-homelab-host_apply", row="yours"),
        # That head applied again since the release failed: on its way again, that release no part of it.
        "release-reapplied": Example(
            "head-release-reapplied", "automation-homelab-host_apply", APPLY, RUNNING, row="waiting"
        ),
        # A refused release's head once a newer one is previewed: ended, still saying what was not released.
        "release-replaced": Example(
            "head-release-replaced",
            "automation-homelab-host_apply@e83be71a4999f9e658a268a714cb642b7b9cc871",
            RELEASE,
            FAILED,
            row="yours",
        ),
        # A head whose release holds an app HQ knows no release of: named for you as one it cannot tell of.
        "release-unread": Example(
            "head-release-unread", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"
        ),
        # That apply failed, so nothing is released.
        "failed": Example("head-apply-failed", "automation-homelab-host_apply", APPLY, FAILED, row="yours"),
    },
)
RULES = HEAD.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the playbooks domain declares."""

    return (HEAD,)
