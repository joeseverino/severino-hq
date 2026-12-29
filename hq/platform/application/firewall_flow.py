"""A firewall path's way from the press to its machine, declared as a sequence:
its lines saved to git, the machine's setup previewed at that commit, and that
applied. The first is the controller's one action. The others are runs of the
playbook that sets the machine up, filed on their head's own workflow
(``automation_heads.HEAD``), where one that waits is approved."""

from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cached_property
from typing import Any

from hq.domains.control_plane.models import OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .action_links import Press
from .asks import DONE, FAILED, IDLE, Standing
from .automation_heads import HEAD, replaced, setup_of
from .change_flow import Landed, approval, merged_by, never_started, undone
from .firewall_change import WORKFLOW, undoing
from .firewall_setup import Saved, applied_alone
from .head_rejection import Rejection
from .host_recap import InSync
from .labels import say
from .quoted import Quoted
from .sequence_steps import PERSON
from .sequences import Example, HeldBack, Read, SequenceSpec, StepSpec, Then
from .tone import Phrase
lazy from .automation_sources import scanning
lazy from .automation_verdict import OUTDATED, outdated, told
lazy from .cadence import ask
lazy from .instance_rows import left, named_by
lazy from .work_runs import run_url, standing

# What a save goes on to, said before its preview has begun.
_REPLACED = "A newer head took its place"


@dataclass(frozen=True)
class Changing(Landed):
    """One change of one path, as the work filed in its instance says it."""

    @property
    def about(self) -> str:
        machine, _, name = self.filed.key.partition("/")
        return say(t"{Phrase(self.names.get('does', 'Change'))} {Quoted(name)} on {Quoted(machine)}")

    @property
    def work(self) -> OperationRequest | None:
        """Its save, None while the request that waits asks another change than the last saved."""

        work, held = next((run for run in self.filed.runs if run != self.undo), None), self.filed.held
        return None if work and held and held.created_at > work.created_at else work

    @cached_property
    def saved(self) -> Saved | None:
        """The path as git holds it: as its change left it, or as what took that back did."""

        return Saved.of(self.undo or self.work)

    @cached_property
    def runs(self) -> tuple[OperationRequest | None, OperationRequest | None, Rejection | None]:
        return self.saved.runs if self.saved is not None else (None, None, None)

    @property
    def alone(self) -> bool:
        return self.saved is not None and self.saved.alone

    @cached_property
    def held_back(self) -> HeldBack | None:
        """Until a worker has the run HQ queued for it alone; any other that applies it is a person's own."""

        saved, apply = self.saved, self.runs[1]
        waits = apply is None or (self.alone and apply.state == OperationRequest.State.QUEUED)
        return HeldBack(saved.work, apply) if saved is not None and self.undo is None and waits else None

    @cached_property
    def never_applied(self) -> bool:
        """There is then nothing to preview, which HQ would not ask for: the list is the one it last read."""

        made = Saved.of(self.work) if self.undo is not None and self.saved is not None else None
        return made is not None and ((apply := made.runs[1]) is None or never_started(apply))

    @cached_property
    def in_sync(self) -> bool:
        """Whether its preview found the machine as the list says already: a change of its reason alone."""

        preview = self.runs[0]
        if preview is None or preview.state != OperationRequest.State.SUCCEEDED:
            return False
        return isinstance(told(preview), InSync)

    @property
    def lapsed(self) -> str:
        """Why nobody can apply what its preview showed, "" while they can:
        its playbook was adopted anew since, or a newer head took its place."""

        preview, apply, turned_down = self.runs
        if preview is None or apply is not None or turned_down is not None or preview.completed_at is None:
            return ""
        return OUTDATED if outdated(preview.input or {}) else _REPLACED if replaced(preview) else ""


def _held(changing: Changing) -> Read | None:
    """Its preview, while the head that holds its commit waits for a person to ask for one, on that head's own way."""

    record = changing.saved.work.resource if changing.saved is not None else None
    way = setup_of(str(record.spec["repository"])) if record is not None else None
    if way is None or way.held is None:
        return None
    return Read(Standing(IDLE, word="Waiting for preview"), within=f"{HEAD.name}:{way.filed}")


def _unsaid(stands: Standing) -> Standing:
    """A run that passed, without what it changed, which the change's title says."""

    return replace(stands, note="") if stands.state == DONE else stands


def _saved(changing: Changing) -> Read | None:
    return Read(merged_by(changing.work) if changing.work is not None else Standing(IDLE))


def _preview(changing: Changing) -> Read | None:
    if changing.never_applied:
        return None
    preview, apply, _no = changing.runs
    if ((preview is None and apply is None) or changing.lapsed) and (held := _held(changing)) is not None:
        return held
    if preview is None and apply is None and changing.saved is not None:
        # HQ asks for it once a scan has read its commit, and that waits for the worker as any work does.
        note = standing(scan).note if (scan := scanning()) is not None else ""
        return Read(Standing(IDLE, since=changing.saved.work.completed_at, word="Waiting for preview", note=note))
    if preview is None:
        return Read(Standing(DONE if apply is not None else IDLE))
    if lapsed := changing.lapsed:
        # The next preview says what would change; one that never comes stalls it, so the path is free again.
        return Read(Standing(IDLE, lapsed, since=preview.completed_at, url=run_url(str(preview.pk))))
    stands = _unsaid(standing(preview))
    return Read(replace(stands, word="No changes") if changing.in_sync else stands)


def _approve(changing: Changing) -> Read | None:
    """The decision that is a person's where HQ does not apply it by itself, made on the head's own way."""

    preview, apply, turned_down = changing.runs
    if changing.saved is None or preview is None or preview.state != preview.State.SUCCEEDED:
        return None
    if changing.never_applied or changing.in_sync or changing.lapsed:
        return None
    if apply is not None:
        return None if changing.alone else Read.approved(apply)
    within = _filed(preview)
    if turned_down is not None:
        return replace(turned_down.read, within=within)
    # HQ applies one only as its preview ends, so what it left then is a person's.
    why = left(preview, changing.saved.work)
    return Read(Standing(IDLE, why, url=run_url(str(preview.pk))), within=within)


def _filed(run: OperationRequest) -> str:
    return run.instance.name if run.instance is not None else ""


def _applied(changing: Changing) -> Read | None:
    if changing.never_applied:
        return None
    preview, apply, _no = changing.runs
    if apply is not None:
        stands = _unsaid(standing(apply))
        # Its head goes on without it once it failed, so that says what is next.
        return Read(stands, within=_filed(apply), alone=changing.alone and stands.state != FAILED)
    if changing.in_sync and preview is not None and changing.saved is not None:
        why = left(preview, changing.saved.work) or "Not needed"
        return Read(Standing(DONE, why, ended=preview.completed_at))
    return Read(Standing(IDLE))


def _merged(work: OperationRequest) -> dict[str, Any]:
    """Once a save ended, read its repository again: the head it made is
    scanned, and previewed as any other (``automation_heads.preview_heads``)."""

    if work.completed_at is not None:
        ask(reads=(REPOSITORY_KIND,), subject=named_by(work).get("repository", ""))
    return {}


def _undo(row: WorkflowInstance) -> Press | None:
    """Undo, while git holds the path as this left it: before anything began
    to apply it, and again once that ended, but never of what an undo left."""

    changing = Changing.of(row)
    if changing.saved is None or changing.undo is not None:
        return None
    asked = changing.saved.work.input or {}
    return undoing(changing.names["machine"], asked.get("was"), asked.get("now"))


APPROVAL: StepSpec[Changing] = StepSpec(
    "Change approval", lambda changing: approval(changing.work, changing.filed.held), PERSON
)
SAVED = StepSpec("Commit", _saved, GITHUB, asked=PERSON, then=Then(OperationRequest.Action.SAVE, _merged))
UNDONE: StepSpec[Changing] = StepSpec("Undone", undone, GITHUB, asked=PERSON)
PREVIEW = StepSpec("Preview", _preview, HOST, asked=SAVED, stalls_after=timedelta(hours=2))
# Decided on its head's own way, whose row in Notifications has the press.
APPROVE = StepSpec("Apply approval", _approve, PERSON)
APPLIED = StepSpec(
    "Apply", _applied, HOST, asked=PREVIEW, on=lambda changing: changing.filed.key.partition("/")[0], retried=True
)

# The example estate's path and its machine (``example_estate.firewall_steps``).
_KEY = "docker-host-01/photos-answer"

FIREWALL = SequenceSpec(
    WORKFLOW,
    (APPROVAL, SAVED, UNDONE, PREVIEW, APPROVE, APPLIED),
    about=lambda changing: changing.about,
    subject=lambda filed: Changing(filed) if filed.runs or filed.held else None,
    stands_on=None,
    follows="run",
    beside=HEAD.name,
    on_preview=applied_alone,
    once_ended=_undo,
    takes_back=lambda row: Changing.of(row).held_back,
    needs=lambda changing, _capability: changing.work is None,
    examples={
        "done": Example("firewall-done", _KEY, row="yours"),
        "added": Example("firewall-added", "docker-host-01/nas-immich", row="yours"),
        "removed": Example("firewall-removed", _KEY, row="yours"),
        "agent-asked": Example(
            "firewall-agent-asked", "docker-host-01/nas-immich", APPROVAL, IDLE, APPROVAL, row="approve"
        ),
        "agent-done": Example("firewall-agent-done", _KEY, row="yours"),
        "rejected": Example("firewall-rejected", _KEY, APPROVE, FAILED),
        "waiting": Example(
            "firewall-waiting",
            _KEY,
            PREVIEW,
            IDLE,
            row="waiting",
            says="Runs after “Empty a cache” on edge-01.",
        ),
        "taken-back": Example("firewall-taken-back", _KEY, row="yours", says="Never applied"),
        "undone": Example("firewall-undone", _KEY, row="yours", says="Reverted"),
        # Each waits for the one reason it is named by, the first for a recap that does not say what else changed.
        **{
            at: Example(f"firewall-{at}", _KEY, APPROVE, IDLE, APPROVE, says=why)
            for at, why in {
                "waits": "Includes other changes",
                "two-paths": "Includes other changes",
                "unapproved": "Not approved in HQ",
                "not-told": "Can't tell what changes on edge-01",
                "other-machine": "Also changes edge-01",
                "behind": "The machine's firewall list is out of date",
                "other-file": "Includes other commits",
                "git-moved": "Firewall list changed since",
            }.items()
        },
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a changed firewall path goes through."""

    return (FIREWALL,)
