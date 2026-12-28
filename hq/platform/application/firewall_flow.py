"""A firewall path's way from the press to its machine, declared as a sequence:
its lines saved to git, the machine's setup previewed at that commit, and that
applied. The first is the controller's one action. The others are runs of the
playbook that sets the machine up, filed on their head's own workflow
(``automation_heads.HEAD``), where one that waits is approved."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cached_property
from typing import Any

from hq.domains.control_plane.models import OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .action_links import Press
from .asks import DONE, FAILED, IDLE, Standing
from .automation_heads import HEAD, Rejection
from .firewall_change import WORKFLOW, undoing
from .firewall_setup import Saved, applied_alone, status_of
from .host_recap import InSync
from .labels import say
from .quoted import Quoted
from .sequence_steps import PERSON
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then
from .tone import Phrase
lazy from .automation_verdict import told
lazy from .cadence import ask
lazy from .instance_rows import carried, left, named_by
lazy from .work_runs import run_url, standing

# What a save goes on to, said before its preview has begun.
_ONLY = "HQ applies it if it shows only this change, else an operator does"


@dataclass(frozen=True)
class Changing:
    """One change of one path, as the work filed in its instance says it."""

    filed: Filed

    @cached_property
    def names(self) -> Mapping[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @property
    def about(self) -> str:
        machine, _, name = self.filed.key.partition("/")
        return say(t"{Phrase(self.names.get('does', 'Change'))} {Quoted(name)} on {Quoted(machine)}")

    @property
    def work(self) -> OperationRequest | None:
        """Its save, None while the request that waits asks another change than the last saved."""

        work, held = next(iter(self.filed.runs), None), self.filed.held
        return None if work and held and held.created_at > work.created_at else work

    @cached_property
    def saved(self) -> Saved | None:
        return Saved.of(self.work)

    @cached_property
    def runs(self) -> tuple[OperationRequest | None, OperationRequest | None, Rejection | None]:
        return self.saved.runs if self.saved is not None else (None, None, None)

    @property
    def alone(self) -> bool:
        """Whether HQ applied it as the save's own next step (``automation_runs.apply_for``),
        which keeps who asked, who approved and why; a person's own press has its preview's reason."""

        apply, work = self.runs[1], self.work
        if apply is None or work is None:
            return False
        kept = ("requested_actor", "requested_interface", "approval_id", "reason")
        return all(getattr(apply, each) == getattr(work, each) for each in kept)

    @cached_property
    def in_sync(self) -> bool:
        """Whether its preview found the machine as the list says already: a change of its reason alone."""

        preview = self.runs[0]
        if preview is None or preview.state != OperationRequest.State.SUCCEEDED:
            return False
        return isinstance(told(preview), InSync)


def _approval(changing: Changing) -> Read | None:
    held = changing.work.approval if changing.work is not None else changing.filed.held
    return Read.asked_of(held) if held is not None else None


def _unsaid(stands: Standing) -> Standing:
    """A run that passed, without what it changed, which the change's title says."""

    return replace(stands, note="") if stands.state == DONE else stands


def _saved(changing: Changing) -> Read | None:
    work = changing.work
    if work is None:
        return Read(Standing(IDLE))
    stands = replace(standing(work), own=True)
    if (merged := status_of(work).merged) is not None:
        stands = replace(stands, note=f"#{merged.number}", url=merged.url)
    return Read(stands)


def _preview(changing: Changing) -> Read | None:
    preview, apply, _no = changing.runs
    if preview is None and apply is None and changing.saved is not None:
        return Read(Standing(IDLE, since=changing.saved.work.completed_at, word="Waiting", note=_ONLY))
    if preview is None:
        return Read(Standing(DONE if apply is not None else IDLE))
    stands = _unsaid(standing(preview))
    return Read(replace(stands, word="In sync") if changing.in_sync else stands)


def _approve(changing: Changing) -> Read | None:
    """The decision that is a person's where HQ does not apply it by itself, made on the head's own way."""

    preview, apply, turned_down = changing.runs
    if changing.saved is None or preview is None or preview.state != preview.State.SUCCEEDED or changing.in_sync:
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
    preview, apply, _no = changing.runs
    if apply is not None:
        stands = _unsaid(standing(apply))
        # Its head goes on without it once it failed, so that says what is next.
        return Read(stands, within=_filed(apply), alone=changing.alone and stands.state != FAILED)
    if changing.in_sync and preview is not None and changing.saved is not None:
        why = left(preview, changing.saved.work) or "Nothing to apply"
        return Read(Standing(DONE, why, ended=preview.completed_at))
    return Read(Standing(IDLE))


def _merged(work: OperationRequest) -> dict[str, Any]:
    """Once a save ended, read its repository again: the head it made is
    scanned, and previewed as any other (``automation_heads.preview_heads``)."""

    if work.completed_at is not None:
        ask(reads=(REPOSITORY_KIND,), subject=named_by(work).get("repository", ""))
    return {}


def _once_ended(row: WorkflowInstance) -> Press | None:
    """Undo, while git holds the path as this left it."""

    changing = Changing(Filed(row.key, row))
    if changing.work is None or changing.saved is None:
        return None
    asked = changing.work.input or {}
    return undoing(changing.names["machine"], asked.get("was"), asked.get("now"))


APPROVAL = StepSpec("Approval", _approval, PERSON)
SAVED = StepSpec("Saved to git", _saved, GITHUB, asked=PERSON, then=Then(OperationRequest.Action.SAVE, _merged))
PREVIEW = StepSpec("Preview", _preview, HOST, asked=SAVED, stalls_after=timedelta(hours=2))
# Decided on its head's own way, whose row on Needs you has the press.
APPROVE = StepSpec("Approve", _approve, PERSON)
APPLIED = StepSpec(
    "Applied", _applied, HOST, asked=PREVIEW, on=lambda changing: changing.filed.key.partition("/")[0], retried=True
)

# The example estate's path and its machine (``example_estate.firewall_steps``).
_KEY = "docker-host-01/photos-answer"

FIREWALL = SequenceSpec(
    WORKFLOW,
    (APPROVAL, SAVED, PREVIEW, APPROVE, APPLIED),
    about=lambda changing: changing.about,
    subject=lambda filed: Changing(filed) if filed.runs or filed.held else None,
    stands_on=None,
    follows="run",
    beside=HEAD.name,
    on_preview=applied_alone,
    once_ended=_once_ended,
    needs=lambda changing, _capability: changing.work is None,
    examples={
        "done": Example("firewall-done", _KEY, row="yours"),
        "added": Example("firewall-added", "docker-host-01/nas-immich", row="yours"),
        "removed": Example("firewall-removed", _KEY, row="yours"),
        "agent-asked": Example("firewall-agent-asked", _KEY, APPROVAL, IDLE, APPROVAL, row="approve"),
        "agent-done": Example("firewall-agent-done", _KEY, row="yours"),
        "rejected": Example("firewall-rejected", _KEY, APPROVE, FAILED),
        "undone": Example("firewall-undone", _KEY, row="yours", says="Undone in git"),
        # Each waits for the one reason it is named by, the first for a recap that does not say what else changed.
        **{
            at: Example(f"firewall-{at}", _KEY, APPROVE, IDLE, APPROVE, says=why)
            for at, why in {
                "waits": "More changes than this path",
                "two-paths": "More changes than this path",
                "unapproved": "No one approved it in HQ",
                "not-told": "What changes on edge-01 is not told",
                "other-machine": "edge-01 changes too",
                "behind": "The machine does not have the list this changed",
                "other-file": "Its commits change more than this list",
                "git-moved": "The list changed in git since",
            }.items()
        },
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a changed firewall path goes through."""

    return (FIREWALL,)
