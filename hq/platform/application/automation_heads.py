"""A playbook whose sidecar says ``previews_head`` is previewed at each new head
of its repository's default branch, declared as a sequence (``HEAD``): the
preview HQ asks for itself on the machines the playbook names, with the head as
its revision; your approval, once that preview shows a change; the run that applies it
(``automation_runs.apply_preview``); and, once that succeeds, the adoption of what the head
changes of HQ's own playbooks and the release of the apps its commit changes
(``app_release_runs.after_setup``). As Argo CD diffs each commit and waits for a sync, a merge
reaches its machines, and HQ's playbooks, only through a press. Each step is read from the runs filed under the playbook's record: docs/Architecture.md,
"Applying each head".
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property, reduce
from operator import or_
from typing import Any

from django.db.models import Q

from hq.domains.control_plane.models import (
    ManagedResource,
    OperationRequest,
    WorkflowInstance,
)
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.playbook_models import AdoptedCatalog
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane.observations.github import HISTORY_KEPT
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import hqs_own

from . import automation_adoption
from .app_release_runs import after_setup, carries, named_on, release_of, released_after, released_since
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .automation_manifest import REVISION_INPUT as REVISION, selects
from .automation_runs import AGAIN, APPLY as APPLY_PRESS
from .automation_sources import commits_between, entry_url, holds, source_head, subject_of
from .derivations import derivation
from .derived_inputs import SETUP_READS
from .findings.steps import Do, Yours
from .head_moves import PREVIEW as PREVIEW_PRESS, Waits, compared, judged
from .head_rejection import Rejection, rejection
from .host_recap import Changes, InSync, NotTold, few_parts, hosts_said, only_moves
from .instance_rows import did_again
from .labels import say
from .projection import projected, read_once
from .quoted import Quoted
from .security import internal_principal
from .sequence_steps import PERSON, Flow, Step
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec, Then, with_setup
from .titled import Titled
lazy from .action_links import Press
lazy from .app_releases import APPLIES
lazy from .app_update_approval import applies_said
lazy from .automation_adoption import Adoption, adopting, operation_registry, scanned_files
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
    CHECK,
    NEVER_STARTED,
    applies_all,
    applying,
    capability_name,
    manifest_of,
    queue_own,
    rejecting,
    resource_key,
    run_title,
    spent,
)
lazy from .automation_verdict import OUTDATED, outdated, told
lazy from .cadence import ask
lazy from .entity_links import entity_link
lazy from .github_estate import repositories
lazy from .instance_rows import Carried, Place, Weighed, handed, refusal, replacing, started
lazy from .instances import flow_of
lazy from .problems import grouped
lazy from .resource_operations import answering
lazy from .run_readings import on_machines
lazy from .work_runs import ACTION_NEEDED, run_url, standings

# HQ's own ask for the previews of a new head.
PREVIEW_HEAD = Titled("automation.head.preview", "Previewed a new head")


@dataclass(frozen=True)
class HeadWay:
    """A playbook's record, and its way to its machines at the head HQ last read."""

    record: ManagedResource
    # What names it: one of its heads, as its work is filed, or "" for the one it stands at now.
    named: str = ""

    @property
    def filed(self) -> str:
        """The key its work at its head is filed under."""

        return _at(self.record.key, self.head)

    @cached_property
    def manifest(self) -> AdoptedProcedure | None:
        found = manifest_of(self.record.spec)
        return found if found is not None and found.previews_head else None

    @cached_property
    def held(self) -> Waits | None:
        """Why its branch's newest head runs nothing until a person asks
        (``head_moves.judged``), None where that waits for nobody."""

        head = read_once("automation_heads.head", source_head)
        if not head or self.manifest is None or not _due(self.manifest, head):
            return None
        if "@" in self.named and self.named != _at(self.record.key, head):
            return None
        return found if isinstance(found := judged(self.manifest, head), Waits) else None

    @cached_property
    def head(self) -> str:
        """The head its newest preview ran at, unless a newer waits for a
        person to ask for one (``held``), else the head of its
        repository's default branch; "" for a playbook that previews none.
        A head that changes none of its paths is never previewed, so the
        one previewed before it still stands for it."""

        if not self.manifest:
            return ""
        previewed = "" if self.held else _previewed(self.record.key)[0]
        return previewed or read_once("automation_heads.head", source_head)

    @property
    def asked(self) -> Asked:
        """Its newest preview, the newest run that acted at its head since,
        each however asked, and the release that run went on to."""

        return (None, None, None) if self.held else _previews().get(self.record.key, (None, None, None))

    @cached_property
    def unpreviewed(self) -> bool:
        """Whether its newest preview failed and nothing took its place, so a person may ask for it again."""

        preview = self.asked[0]
        if preview is None or not spent(preview) or self.applied is not None or self.rejected is not None:
            return False
        return not self.behind

    @property
    def applied(self) -> OperationRequest | None:
        """The run that applies its head, under way or done; None once one
        failed (``spent``), which leaves its head to be applied again."""

        apply = self.asked[1]
        return None if apply is None or spent(apply) else apply

    @property
    def failed(self) -> bool:
        """Whether its apply failed and its own press does it again: its
        preview still says what that would change, nobody turned it down, and no later run settled it (``did_again``)."""

        preview, apply, _release = self.asked
        if preview is None or preview.instance is None or apply is None or self.applied is not None:
            return False
        return preview.instance.ended_at is None and self.told is not None and self.rejected is None

    @cached_property
    def stands(self) -> tuple[Standing | None, ...]:
        """How its preview, its apply and its release stand, read once for every step."""

        found = iter(standings(each for each in self.asked if each is not None))
        return tuple(next(found) if each is not None else None for each in self.asked)

    @cached_property
    def release(self) -> Mapping[str, Any]:
        """What its apply goes on to release, {} for nothing: as its approval
        named it once applied, else as it stands now (``release_of``)."""

        if (apply := self.applied) is not None:
            return hands if "operation" in (hands := handed(apply)) else {}
        manifest = None if isinstance(self.told, InSync) else self.manifest
        return release_of(manifest, self.head, self.adoption) if manifest is not None and self.head else {}

    @cached_property
    def adoption(self) -> Adoption | None:
        """What its head changes of HQ's own playbooks that waits to be adopted."""

        return adopting(self.head) if self.head else None

    @property
    def adopts_alone(self) -> Adoption | None:
        """What waits to be adopted by a decision of its own: nothing is left to apply that would adopt it."""

        apply = self.applied
        applied = (
            apply.state == OperationRequest.State.SUCCEEDED if apply is not None else isinstance(self.told, InSync)
        )
        return self.adoption if applied else None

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
        """Whether its preview, which passed, is no longer its playbook's (``outdated``): any other stands as
        its run does, in the words of each way that run is a step of. One whose apply began stays its preview, though
        adopting the head moves its playbook, as one turned down does."""

        preview = self.asked[0]
        if preview is None or preview.state != OperationRequest.State.SUCCEEDED or self.rejected is not None:
            return False
        return outdated(preview.input or {}) and not _began(preview)

    @cached_property
    def rejected(self) -> Rejection | None:
        """Who turned its head down, None while nobody did, or once a run applied it since."""

        return rejection(self.asked[0]) if self.asked[0] is not None and self.applied is None else None

    @cached_property
    def loads(self) -> tuple[str, ...]:
        """Each Caddyfile its approval lets through (``WithSetup``): as that named it once applied, else as it waits now."""

        if (apply := self.applied) is not None:
            return tuple(handed(apply).get("caddyfiles", ()))
        return tuple(with_setup().waits(self.asked[0])) if self.asked[0] is not None else ()

    @property
    def behind(self) -> bool:
        """Whether a newer head is still to be scanned or previewed, before which nobody knows what applying it does."""

        head = source_head()
        return self.manifest is not None and (scanned_files(head) is None or _due(self.manifest, head))

    @property
    def instance(self) -> WorkflowInstance | str:
        """The workflow its newest preview is filed in, else the key one would be filed under."""

        return (self.asked[0].instance if self.asked[0] is not None else None) or self.filed

    @property
    def waits(self) -> bool:
        """Whether its head is still to be applied, one whose preview failed too; not one rejected or with nothing to apply."""

        if self.behind:
            return True
        if self.rejected is not None or isinstance(self.told, InSync):
            return False
        return (apply := self.applied) is None or apply.state != OperationRequest.State.SUCCEEDED

    @property
    def row(self) -> WorkflowInstance | None:
        """The workflow its press is on, None while a newer head is to replace it (``behind``)."""

        return self.asked[0].instance if self.asked[0] is not None and not self.behind else None

    @cached_property
    def told(self) -> InSync | Changes | NotTold | None:
        """What its preview says would change, None until one of its playbook as adopted now passed."""

        preview, standing = self.asked[0], self.stands[0]
        if preview is None or standing is None or standing.state != DONE or self.outdated:
            return None
        return told(preview)

    @property
    def press(self) -> Press | None:
        """The press that previews its head, where that waits for it (``held``) or failed; or that
        applies its head: of its newest preview; or the one that adopts what it changes, where that alone is left."""

        if self.manifest is not None and (self.held is not None or self.unpreviewed):
            commit = {"operation": self.manifest.id, "revision": self.head}
            return Press(PREVIEW_PRESS, commit, sends=commit, intent="Preview again" if self.unpreviewed else "")
        if (alone := self.adopts_alone) is not None:
            scan = {"proposal": str(alone.proposal.pk)}
            return Press(automation_adoption.ADOPT, scan, sends=scan)
        if (preview := self.asked[0]) is None or spent(preview):
            return None
        return applies_all(preview)

    @property
    def playbook(self) -> str:
        """What its steps run."""

        return Quoted(_playbook(self.record))


def _vouch(way: HeadWay) -> Read | None:
    """The person's press before the preview of a head HQ does not preview by itself; None for any other."""

    return Read(Standing(IDLE, way.held.said), yours=True) if way.held is not None else None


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
            return Read(standing, yours=way.unpreviewed)
        case InSync():
            return Read(replace(standing, note="", word="No changes"))
        case Changes() | NotTold():
            return Read(replace(standing, note=way.playbook, word="Passed"))


def _approve(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    preview, apply, _release = way.asked
    if preview is None or way.told is None:
        # A preview that failed leaves a person nothing to approve.
        return Read(Standing(IDLE), by=HOST if preview is not None and spent(preview) else "")
    if isinstance(way.told, InSync):
        return Read(Standing(DONE, word="Not needed", ended=preview.completed_at))
    if (found := way.rejected) is not None:
        return found.read
    if apply is not None:
        return Read.approved(apply)
    # Its preview's page shows what would change, or all it left, beside the press that applies it.
    return Read(Standing(IDLE, way.told.said, url=run_url(str(preview.pk))), yours=True)


def _apply(way: HeadWay) -> Read | None:
    if not way.head:
        return None
    apply = way.stands[1]
    if apply is not None:
        return Read(replace(apply, note=apply.note or way.playbook), yours=way.failed)
    if way.stands[0] is None or not isinstance(way.told, InSync):
        return Read(Standing(IDLE))
    return Read(Standing(DONE, word="Not needed", ended=way.stands[0].ended))


def _release(way: HeadWay) -> Read | None:
    if not way.release:
        return None
    _ran, apply, release = way.asked
    stands = way.stands[2] or refusal(apply) or Standing(IDLE)
    if apply is not None and stands.state == FAILED and (since := released_since(apply, way.head)) is not None:
        (stands,) = standings((since,))
        return Read(stands, instead=str(release.pk) if release is not None else "")
    return Read(stands)


def _caddyfiles(way: HeadWay) -> Read | None:
    """How each server's load of the Caddyfile its approval lets through
    stands. It ends as they do: one that failed is its server's own to say."""

    if not way.loads:
        return None
    if (apply := way.applied) is None or (loads := started(apply)) is None:
        return Read(Standing(IDLE)) if refusal(apply) is None else None
    runs = list(OperationRequest.objects.filter(pk__in=loads).select_related("resource").order_by("input__server"))
    if not runs:
        return None
    parts = tuple(
        Step(str(run.input["server"]), stands, by=HOST) for run, stands in zip(runs, standings(runs), strict=True)
    )
    moving = min(
        (each.standing for each in parts if each.standing.state in (RUNNING, QUEUED)),
        key=lambda stands: stands.state != RUNNING,
        default=None,
    )
    if moving is not None:
        return Read(Standing(moving.state, since=min(each.created_at for each in runs)), parts)
    failed = any(each.standing.state == FAILED for each in parts)
    ended = max(each.completed_at for each in runs if each.completed_at)
    loaded = [each.title for each in parts if each.standing.state != FAILED]
    note = on_machines("Loaded", *loaded) if loaded else ""
    return Read(Standing(DONE, note, ended=ended, word=ACTION_NEEDED if failed else ""), parts)


def _adopt(way: HeadWay) -> Read | None:
    """How what its head changes of HQ's playbooks stands: adopted, by whom
    ever; with its apply; or a decision of its own. None where it changes none."""

    if not way.head:
        return None
    if way.adoption is None:
        adopted = AdoptedCatalog.objects.filter(proposal__revision=way.head).values_list("created_at", flat=True)
        at = read_once(f"automation_heads.adopted:{way.head}", adopted.last)
        return Read(Standing(DONE, word="Adopted", ended=at)) if at is not None else None
    if (alone := way.adopts_alone) is None:
        return Read(Standing(IDLE), by=HOST)
    return Read(Standing(IDLE, url=entry_url(alone.proposal)), yours=True)


def _carries(way: HeadWay) -> Carried | None:
    """What its reader weighs before they approve it (``applies_said``), kept
    as approved once applied but for what is then left to adopt."""

    if way.held is not None:
        by = way.held.by
        who = (Weighed(label=str(by.label), said=str(by.value)),) if by.value else ()
        return Carried(on=_acts_on(way), weighed=(*who, *compared(way)))
    if (applied := way.applied is not None) and way.adopts_alone is None:
        return None
    adopts = way.adoption.bound if way.adoption is not None else {}
    commits, release, loads = ({}, {}, ()) if applied else (way.commits, way.release, way.loads)
    said = applies_said(commits, release, adopts, loads)
    brings = () if applied else compared(way)
    return Carried(on=_acts_on(way), weighed=(*brings, *(Weighed.of(label, answer) for label, answer in said)))


def _acts_on(way: HeadWay) -> tuple[Place, ...]:
    """Each machine its playbook runs on, then each other its preview says it would change."""

    if (preview := way.asked[0]) is None:
        return _places(way.manifest.hosts if way.manifest is not None and way.held is not None else ())
    changes = (host for host, each in hosts_said(preview).items() if each.changed != 0)
    return _places(dict.fromkeys((*(preview.input or {}).get("hosts", ()), *changes)))


def _places(hosts: Iterable[str]) -> tuple[Place, ...]:
    return tuple(Place(name=host, url=entity_link("machine", host).url) for host in hosts)


def _about(way: HeadWay) -> str:
    """What its press applies: what alone it changes, else what it runs and the commit that brings (``brings``)."""

    preview = way.asked[0]
    if way.told is not None and preview is not None and (only := only_moves(preview)):
        return _applies(only, subject_of(way.head), len(way.commits.get(APPLIES, {})) - 1)
    named = brings(way.manifest, preview.input or {}, before=preview.created_at, by=preview) if preview else ""
    return named or _applies(way.playbook, subject_of(way.head))


def _applies(playbook: str, subject: str, rest: int = 0) -> str:
    """``playbook``, then the commit it applies by its ``subject`` ("" for one HQ has not read) and ``rest`` more."""

    if not subject:
        return playbook
    applied = say(t"{Quoted(playbook)}: {Quoted(subject)}")
    return say(t"{applied} and {rest} more") if rest > 0 else applied


def _playbook(record: ManagedResource) -> str:
    return run_title(str((record.spec or {}).get("operation", "")), automation_adoption.playbook_titles())


def brings(
    manifest: AdoptedProcedure | None,
    bound: Mapping[str, Any],
    *,
    before: datetime,
    by: OperationRequest | None = None,
) -> str:
    """What a run of ``manifest`` ``bound`` as its input applies at a head:
    its playbook, so two of one commit read apart, or the few parts of it the run
    ``by`` says it plays, then that commit by its
    subject, and how many more came with it by what had succeeded
    ``before``; "" for a playbook that previews none."""

    revision = str((bound.get("parameters") or {}).get(REVISION, ""))
    if manifest is None or not manifest.previews_head:
        return ""
    commits = commits_applied(manifest, revision, bound.get("hosts") or (), before=before)
    rest = len(commits.get(APPLIES, {})) - 1
    played = few_parts(by) if by is not None else ""
    named = Quoted(played) or run_title(manifest.id, automation_adoption.playbook_titles())
    return _applies(named, subject_of(revision), rest)


def _called(row: WorkflowInstance) -> str:
    run = next(iter(row.runs), None)
    if run is None or run.resource is None:
        return ""
    return brings(manifest_of(run.resource.spec), run.input or {}, before=run.created_at, by=run)


def _at(key: str, revision: str) -> str:
    return f"{key}@{revision}"


def head_flow(manifest: AdoptedProcedure, bound: Mapping[str, Any]) -> Flow | None:
    """The way a run of ``manifest`` bound as ``bound`` is a step of: its
    playbook's at the revision it runs, so each run of a playbook that
    previews each head stands on that head's way however it was asked, held
    or queued, and a newer one replaces a failed one; none for any other
    playbook. It hands on the release ``bound`` names (``release_of``),
    the scan its approval adopts, by its id and its digest, and each
    Caddyfile it lets through (``sequences.WithSetup``)."""

    revision = (bound.get("parameters") or {}).get(REVISION)
    if not manifest.previews_head or not revision:
        return None
    release = bound.get("release") or {}
    hands = release and {**release, "commits": named_on(release["hosts"], str(revision))}
    if adopts := bound.get("adopts"):
        hands = {**hands, "proposal": adopts["proposal"], "digest": adopts["digest"]}
    if caddyfiles := bound.get("caddyfiles"):
        hands = {**hands, "caddyfiles": caddyfiles}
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
        and _on(each.input, preview.input["hosts"])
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


def _began(preview: OperationRequest) -> bool:
    """Whether a run that acts at the head of ``preview``, on its machines, began after it and did not fail."""

    states = (OperationRequest.State.CLAIMED, OperationRequest.State.SUCCEEDED)
    at = {"instance__workflow": HEAD.name, "instance__key": preview.instance.key} if preview.instance else {}
    since = OperationRequest.objects.filter(**at, resource=preview.resource_id, created_at__gt=preview.created_at)
    began = since.filter(state__in=states).exclude(input__has_key=CHECK).values_list("input", flat=True)
    return any(_on(asked, preview.input["hosts"]) for asked in began)


def _way_of(preview: OperationRequest) -> Asked | None:
    """What was last asked on the way ``preview`` ran on, None where it ran at no head."""

    flow, record = flow_of(preview), preview.resource
    return _previews()[record.key] if flow is not None and flow.sequence == HEAD.name and record is not None else None


def replaced(preview: OperationRequest) -> bool:
    """Whether ``preview`` ran at a head and is not the one its playbook's way stands on."""

    if (way := _way_of(preview)) is None or preview.resource is None:
        return False
    return way[0] != preview or HeadWay(preview.resource).held is not None


def acted(preview: OperationRequest) -> OperationRequest | None:
    """The run that did what ``preview`` showed, however asked, None while none did."""

    if (way := _way_of(preview)) is not None:
        run = way[1]
    else:
        once = applying(preview)
        run = answering([(None, OperationRequest.Action.RUN, once)]).get(once)
    return None if run is None or spent(run) else run


def again(run: OperationRequest) -> Press | None:
    """The press that does again what ``run``, which ended, was asked: of one
    that failed to apply a head, that head's own Apply, with all its approval
    does, and none once it was applied or replaced; of any other, its playbook as it was asked."""

    asked, record, flow = run.input or {}, run.resource, flow_of(run)
    manifest = operation_registry().get(str(asked.get("operation")))
    if manifest is None or record is None:
        return None
    if CHECK in asked or not spent(run) or not manifest.previews_head or flow is None:
        return Press(capability_name(manifest.id), given={AGAIN: str(run.pk)}, variant=AGAIN)
    way = HeadWay(record)
    return way.press if flow.key == way.filed and way.failed else None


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

    since = settled_at(manifest, hosts) if in_sync else applied_at(resource_key(manifest.id), hosts, before)
    return commits_between((since,), revision)


def applied_at(key: str, hosts: Collection[str], before: datetime | None = None) -> str:
    """The commit the playbook whose record is ``key`` last succeeded at on ``hosts``, by ``before`` where given."""

    settled = (asked for at, asked in _applied().get(key, ()) if (before is None or at < before) and _on(asked, hosts))
    return next((str(asked["parameters"].get(REVISION, "")) for asked in settled), "")


def settled_at(manifest: AdoptedProcedure, hosts: Collection[str]) -> str:
    """The newest commit ``manifest`` was applied at on ``hosts``, or a
    preview found nothing to change there at; "" for none."""

    ran = OperationRequest.objects.filter(
        resource__key=resource_key(manifest.id), state=OperationRequest.State.SUCCEEDED
    )
    settled = (
        str(run.input["parameters"].get(REVISION, ""))
        for run in ran.order_by("-created_at")[:HISTORY_KEPT].iterator(chunk_size=10)
        if _on(run.input, hosts) and (CHECK not in run.input or isinstance(told(run), InSync))
    )
    return next(settled, "")


def _set_up_on(manifest: AdoptedProcedure, host: str) -> Collection[str]:
    """The machines ``manifest`` sets ``host`` up by: itself, or, where it does not run there, each it runs on."""

    return (host,) if manifest.admits(MACHINE_KIND, host) else manifest.hosts


def _on(asked: Mapping[str, Any], hosts: Collection[str]) -> bool:
    """Whether the run ``asked`` for ran on each of ``hosts``."""

    return set(hosts) <= set(asked["hosts"])


def ran_for(run: OperationRequest, host: str) -> bool:
    """Whether ``run`` was asked for where its playbook sets ``host`` up, and not on other machines alone."""

    return (manifest := manifest_of(run.input)) is not None and _on(run.input, _set_up_on(manifest, host))


def set_up_for(setup: str, hosts: Iterable[str], commit: str) -> bool:
    """Whether the playbook ``setup`` has nothing left to do on ``hosts`` for ``commit`` (``settled_at``)."""

    manifest = operation_registry().get(setup)
    return manifest is not None and all(
        holds(settled_at(manifest, _set_up_on(manifest, host)), commit) for host in hosts
    )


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


@dataclass(frozen=True, slots=True)
class SetupAhead:
    """What a setup waiting to be applied means for the apps of one machine it hands a release to."""

    # The page of each commit a release there applies that also changes what the apps there stand on, not
    # applied for it yet; none HQ cannot tell of, by its scans and the applies it reads back to.
    commits: frozenset[str] = frozenset()
    # The setup's page while the apps there wait for it, "" once it was turned down.
    url: str = ""
    # Whether it is being applied.
    applying: bool = False


def setup_ahead(host: str) -> SetupAhead:
    """What the apps of ``host`` wait for, whichever machine the setup's playbook runs on."""

    return _setups_ahead().get(host, SetupAhead())


@projected
def setup_of(repository: str) -> HeadWay | None:
    """The setup ``repository`` brings that still waits to be applied
    (``HeadWay.waits``), which what else its commits bring goes with; None for none."""

    scan = automation_adoption.scan_result()
    if scan is None or scan.repository != repository:
        return None
    return next((way for _key, way in sorted(_ways().items()) if way.waits), None)


def _ways() -> Mapping[str, HeadWay]:
    """The way of each playbook with a head previewed or held (``HeadWay.held``), by its record's key."""

    return {key: way for key, way in HEAD.now().items() if way.asked[0] is not None or way.held is not None}


@derivation("automation.setups_ahead", reads=SETUP_READS)
def _setups_ahead() -> dict[str, SetupAhead]:
    """The setup each machine it hands a release to (``released_after``) waits for, derived once per change."""

    head, found = source_head(), dict[str, SetupAhead]()
    for manifest in operation_registry().values():
        if (after := released_after(manifest, head)) is None:
            continue
        way = _ways().get(resource_key(manifest.id))
        waits = way if way is not None and way.waits else None
        apply = waits.applied if waits is not None else None
        done = apply is not None and apply.state == OperationRequest.State.SUCCEEDED
        hands = waits.release.get("hosts", ()) if waits is not None and not done else ()
        for host in after[1]:
            commits = _set_up_by(manifest, host, head)
            if commits or host in hands:
                held = found.get(host, SetupAhead())
                found[host] = SetupAhead(
                    held.commits | commits,
                    held.url or (HEAD.url(waits.instance) if waits else ""),
                    held.applying or (apply is not None and not done),
                )
    return found


def _set_up_by(manifest: AdoptedProcedure, host: str, head: str) -> frozenset[str]:
    """The page of each commit a release at ``head`` applies on ``host`` that ``manifest`` has yet to set it up for."""

    released = {page for each in carries((host,), head).get(APPLIES, {}).values() for page in each}
    parents = {each["sha"]: each.get("parents") for held in repositories().values() for each in held.history}
    waits = (
        commits_applied(manifest, head, _set_up_on(manifest, host), in_sync=True).get(APPLIES, {}) if released else {}
    )
    return frozenset(
        page
        for each in waits.values()
        for page in released & each.keys()
        for sha in [page.rpartition("/")[2]]
        if (before := scanned_files(next(iter(parents[sha] or ()), ""))) and (now := scanned_files(sha))
        if _changes(manifest, before, now)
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
    was adopted anew since its preview of ``head``, which nothing applied:
    one preview for each head and each revision of its playbook. A head not
    yet scanned waits for its scan; one with no preview or scan before it is due."""

    since, revision = _previewed(key := resource_key(manifest.id))
    if since == head:
        preview = _previews()[key][0]
        return revision != manifest.revision and not _began(preview) and rejection(preview) is None
    after = scanned_files(head)
    if after is None:
        return False
    before = scanned_files(since) if since else None
    return before is None or _changes(manifest, before, after)


def settled() -> None:
    """Have read again what waits while a setup does, as one may no longer (``WithSetup.reads``)."""

    if reads := with_setup().reads:
        ask(reads=reads)


def preview_heads() -> None:
    """Queue, as HQ, a preview of each adopted playbook that previews each
    head, at the head of its repository's default branch, once for each head
    that changes one of its paths and each revision of the playbook it runs
    as. Called wherever one may have become due: a reading of the
    repositories or a scan is stored, or a playbook change is adopted or
    rejected. It runs the playbook as adopted, whatever the head changes of
    it, so nothing of the head's change to HQ's own playbooks runs before a person
    adopts them. What the playbook reads or runs from its repository there does run, as the login it
    has, so a head no person HQ knows merged is refused (``head_moves.vouch``) and waits
    for one to ask, and the older head's way ends."""

    head = source_head()
    if not head:
        return
    for manifest in operation_registry().values():
        if not manifest.previews_head or not _due(manifest, head):
            continue
        parameters = manifest.input_type.model_validate({REVISION: head}).model_dump(mode="json")
        bound = {"operation": manifest.id, "revision": manifest.revision, "parameters": parameters}
        with hqs_own(PREVIEW_HEAD):
            refused = queue_own(
                manifest,
                {**bound, "hosts": list(manifest.hosts), CHECK: True},
                principal=internal_principal("controller"),
                once=f"{manifest.id}:check:{head}:{manifest.revision}",
            )
        if refused and isinstance(judged(manifest, head), Waits):
            leaves = previewing(head_flow(manifest, bound))
            if leaves is not None:
                leaves()


_READ = Yours(Do("Review the preview, then apply it.", label="Open preview"))
_FAILED = Yours(Do("Open the run to see why it failed.", label="Open run"))

WAITS = Finds(
    "head-change-waits",
    "Merged changes waiting to apply",
    remedy=_READ,
    mends=lambda step: _READ if step.turned_down else _FAILED,
    clears="its apply runs, it is rejected, or a newer head previews with nothing to change",
    under_way="a merge to its branch changes the machines a playbook runs on once applied",
    failed="its preview, its apply or the release after it failed",
)

ADOPTION_WAITS = Finds(
    "head-adoption-waits",
    "Playbook changes waiting to be adopted",
    remedy=Yours(Do("Review the changes, then adopt them.", label="Open changes")),
    clears="the change is adopted or rejected, or a newer head takes its place",
    under_way="a merge changes HQ's playbooks and leaves nothing to apply on the machines",
    failed="",
)

PREVIEW_WAITS = Finds(
    "head-preview-waits",
    "Merged changes waiting for a preview",
    remedy=Yours(Do("Read the commit, then preview it.", label="Open")),
    clears="an operator previews it, or a newer head takes its place",
    under_way="no person who may run the playbook merged the commit",
    failed="",
)

VOUCH = StepSpec("Preview approval", _vouch, PERSON, takes=PREVIEW_PRESS, finds=PREVIEW_WAITS)
# HQ's sweep asks for it as it reads a new head (``preview_heads``), and a preview runs well inside this.
PREVIEW = StepSpec("Preview", _preview, HOST, takes=PREVIEW_PRESS, stalls_after=timedelta(hours=2))
APPROVE = StepSpec("Apply approval", _approve, PERSON, takes=APPLY_PRESS, finds=WAITS)
# Each of these two, once failed, is settled by a later run of its playbook, however asked, so its way stays open for one.
APPLY = StepSpec(
    "Apply", _apply, HOST, takes=APPLY_PRESS, then=Then(OperationRequest.Action.RUN, after_setup), retried=True
)
# The apply adopts it, and a person where nothing is left to apply.
ADOPT = StepSpec("Adopt", _adopt, PERSON, takes=automation_adoption.ADOPT, finds=ADOPTION_WAITS)
RELEASE = StepSpec("Release", _release, HOST, asked=APPLY, retried=True)
CADDYFILES = StepSpec("Caddy files", _caddyfiles, HOST, asked=APPLY)

HEAD = SequenceSpec(
    "head_apply",
    (VOUCH, PREVIEW, APPROVE, APPLY, ADOPT, RELEASE, CADDYFILES),
    about=_about,
    record=OPERATION_KIND,
    subject=lambda filed: HeadWay(filed.record, filed.key),
    # Its preview and its apply each ran at the head they name.
    stands_on=None,
    filed_as=lambda way: way.filed,
    press=lambda way: way.press,
    rejects=lambda way: (
        rejecting(str(preview.pk))
        if (preview := way.asked[0]) and not spent(preview) and way.adopts_alone is None
        else None
    ),
    called=_called,
    carries=_carries,
    # The loads its last step reads are each a site's own work.
    beside="site",
    # A head is applied once, by whichever command asked, and its preview never once turned down.
    needs=lambda way, capability: way.applied is None and (capability != APPLY_PRESS or way.rejected is None),
    again=did_again,
    finds=WAITS,
    examples={
        # HQ's preview of the newest head failed, and a person's preview of it passed since, with nothing to change.
        "superseded": Example("head-superseded", "automation-homelab-host_apply"),
        # HQ's preview of the newest head runs: its apply and its reject are refused for that one reason.
        "previewing": Example(
            "head-previewing", "automation-homelab-host_apply", PREVIEW, RUNNING, APPROVE, row="waiting"
        ),
        # HQ previews nothing of a head no person it knows merged, until one asks.
        "held": Example("head-held", "automation-homelab-host_apply", VOUCH, IDLE, VOUCH, row="run"),
        # That preview failed: nothing of it to apply or reject, and a person may ask for it again.
        "preview-failed": Example(
            "head-preview-failed", "automation-homelab-host_apply", PREVIEW, FAILED, PREVIEW, row="run"
        ),
        # A head that changes the machines and HQ's own playbooks: one approval applies it and adopts them.
        "waits": Example("head-change-waits", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # One that changes a variables file every playbook reads: named by it, and by one count of them.
        "varies": Example("head-varies", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # One that changes HQ's playbooks alone, which waits for that decision.
        "adopts": Example("head-adoption-waits", "automation-homelab-host_apply", ADOPT, IDLE, ADOPT, row="approve"),
        # HQ's passed preview of a head, its playbook adopted anew since, and HQ's preview at the playbook
        # as adopted now, passed with changes: yours to approve.
        "adopted": Example(
            "head-previewed-then-adopted", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"
        ),
        # HQ's preview passed and what it stated never reached HQ, so what would change is not known: yours to decide.
        "untold": Example("head-untold", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # HQ's preview passed with changes, and an agent's apply of it, with the release after it, is held.
        "asked": Example("head-asked", "automation-homelab-host_apply", APPROVE, IDLE, APPROVE, row="approve"),
        # That preview turned down: nobody's to do.
        "rejected": Example("head-rejected", "automation-homelab-host_apply", APPROVE, FAILED, row="yours"),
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
        # A head whose approval lets each server's Caddyfile through, each to load once the release is done.
        "loads": Example("site-setup-releasing", "automation-homelab-host_apply", RELEASE, RUNNING, row="waiting"),
        # That apply failed, so nothing is released: the same press applies it again, with all its approval did.
        "failed": Example("head-apply-failed", "automation-homelab-host_apply", APPLY, FAILED, APPLY, row="approve"),
    },
)
RULES = HEAD.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the playbooks domain declares."""

    return (HEAD,)
