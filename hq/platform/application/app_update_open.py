"""The presses that have an app update's pull request opened: Create PR, and
Fix, which carries a hardening change through its own.

Create PR has Renovate open the pull request of an app's newer release.

The press asks a run of the app's one repository (``request_open``), naming
the branch the last run's report says Renovate holds it under as Renovate's
``checkedBranches``, as if its box on the Dependency Dashboard were ticked.
The run's outcome says what became of the branch and the pull
request it opened, and that pull request comes back through the
repository's reading, when the update's state moves to Approve.

Its security properties: the press is the read ``project.dependency_updates.run``
asks, of one subject, under the same consent and audit; the run's token holds
that one repository.

Fix: one press carries a container's hardening fix from its Compose change
to the container running it. It declares a ``github.proposal`` record of the
edit that meets the check and asks the controller's ``propose`` of it
(``controller/providers/github_propose.go``), which commits the file on a
branch of HQ's own and opens the pull request, reporting the commit it made.
The pull request is then an app update (``app_update_flow.UPDATE``), and the
press is its approval: once a reading of the repository, which a check's end
on GitHub makes due, holds every check on that commit passed, the sweep
(``fixes_due``) queues the approval's merge, and its apply follows as an
approval's does (``app_update_approval``). The press fixes the playbook
that applies it and the machines it runs on, refused as an approval would be.

Its security properties:

- The merge only ever lands the head HQ committed. The chain is bound to the
  commit the proposal reported making (``GitHubProposalStatus.committed``),
  never to a head read later; a head that moved since stops it, said on the
  update, and only a person's approval of the new head merges it. GitHub
  refuses a merge whose head moved after the press (``head_moved``).
- Only a branch under HQ's proposal prefix is merged: the update must be from
  the branch the press proposed, under ``PROPOSAL_BRANCH``, opened by HQ's App
  from the repository itself (``AppUpdate.proposed``), changing the one file
  the press proposed and nothing beside it, into the default branch. The
  controller refuses a commit of its own whose parent is not the default
  branch's head, so a push under it never rides along.
- A failing or missing check never merges: the merge waits while the
  checks run, and a merge GitHub finds checks failing on is refused. A press
  carries the chain through one conclusion of them: a failure ends it, and a
  later pass merges nothing until a new press.
- A person's press is the one approval, and every step is audit-attributed to
  them: each is asked as the press's requester and its approver
  (``resource_operations.acting_for``), and the merge and the apply are
  refused once that person may no longer run the playbook
  (``security.held_now``). An agent's press waits for a person every time, as
  an approval's does.
- The edit is HQ's own (``containers.hardening``) and names only the service
  and the file the container runs from, in the repository ``managed_by``
  finds; the controller writes only that file, in a repository HQ's update
  plan names, under a token for that repository alone. One branch per
  container and check, so asking again answers the pull request already open.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from django.db import transaction
from django.utils.text import get_text_list
from pydantic import Field

from hq.domains.control_plane.models import OperationRequest, WorkflowInstance
from hq.domains.control_plane.provider_adapters.github import PROPOSAL_BRANCH, PROPOSAL_KIND
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KINDS
lazy from hq.domains.jobs.models import JobState

from .app_update_approval import RUNS_ITS_PLAYBOOK, WAITS_FOR_SETUP, App, Holder
from .asks import DONE, FAILED, RUNNING, Asked, AskedAnswer, Standing
from .checks import Need
from .command_fields import Describe
from .command_target import Addressed
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound, Refused
from .security import Capability
lazy from .action_links import Press
lazy from .app_update_approval import applies_on, held_back, merge_fix, reaching, releasing
lazy from .app_update_flow import UPDATE as SEQUENCE, acted_on
lazy from .app_updates import Managed, UpdateKind, UpdateState, managed_by, of_app, update_state
lazy from .approval_review import ChangePreview, compared_with
lazy from .approval_subjects import Change, Declaration, Declares, every_call
lazy from .cadence import ask, controller_standing
lazy from .capabilities import Consented, consent
lazy from .containers.running import containers
lazy from .containers.standard import STANDARD
lazy from .dependency_updates import Branch, asked_at, last_run, opted_in, request_open
lazy from .findings.model import matter_key
lazy from .infrastructure import save_carried
lazy from .instance_rows import REFUSED, WAITS, Carried, Move, go_on, named_by, refusal, waits
lazy from .labels import dotted, lower_first
lazy from .landings import Landing
lazy from .resource_operations import (
    OperationAsked,
    carry_on,
    declare_one,
    request_step,
)
lazy from .standards import Standing as Met
lazy from .topology_estate import machine_node
lazy from .ui import ended

if TYPE_CHECKING:
    from .containers.running import Container

OPTED_IN = Need(
    "opted-in",
    lambda states: all(opted_in(each.managed.repository) for each in states if each.managed),
    "Its repository is not opted in to dependency updates",
)

OPEN = "app_update.open"
# What its button says: it has a pull request made, where "Open" opens a page.
LABEL = "Create PR"
FIX = "container.hardening.apply"


@dataclass(frozen=True, slots=True)
class OpenUpdateCommand:
    """The app whose update Renovate is to open."""

    repository: Holder
    app: App


def _held_branch(states: tuple[UpdateState, ...]) -> Branch | None:
    return next((state.branch for state in states if state.kind is UpdateKind.HELD and state.branch), None)


def _pending(named: Mapping[str, Any]) -> tuple[UpdateState, ...] | None:
    """Where the update of each container of the app ``named`` stands, None
    where Renovate holds or opened nothing for it."""

    items = of_app(named.get("repository", ""), named.get("app", ""))
    states = tuple(state for item in items if (state := update_state(item)) is not None)
    offered = _held_branch(states) or any(
        (state.pull and state.pull.live) or state.kind in {UpdateKind.OPEN, UpdateKind.MERGED} for state in states
    )
    return states if offered else None


@transaction.atomic
def open_update(command: OpenUpdateCommand, *, current: tuple[UpdateState, ...]) -> AskedAnswer:
    """Ask a run of the app's repository that opens the branch Renovate holds it under."""

    # Asked again while it is under way, or once Renovate opened it, it is
    # the same request: answered with where it stands, never refused.
    if under_way := next((state.pull for state in current if state.pull and state.pull.live), None):
        return Asked(
            under_way, message=ended(f"Already requested. {dotted(under_way.label, under_way.note)!s}")
        ).answer()
    held = _held_branch(current)
    if held is None:
        return Asked(Standing(DONE, OPENED), message=OPENED).answer()
    return request_open(command.repository, held.branch if held.held else "", message=ASKED)


def open_standing(repository: str, branch: Branch) -> Standing | None:
    """How the last Create PR of ``branch`` stands, as the one fact its card
    says it under: the run asked, running, failed, or ended having opened
    its pull request. None before one is asked, and once the run left the
    branch held, when the update's state says what Renovate waits for."""

    if asked_at(repository) is not None:
        said = controller_standing().cannot("")
        return _opening(f"{RENOVATE} is asked", said)
    run = last_run(repository)
    if run is None:
        return None
    if run.seen == JobState.RUNNING:
        return _opening("Renovate is running")
    if run.seen != JobState.SUCCEEDED:
        return Standing(FAILED, str(dotted(RENOVATE, run.seen.label, ASKS_AGAIN)), word="Failed")
    if branch.pull_request is None:
        return None
    return _opening(f"Renovate opened pull request #{branch.pull_request}", "")


# How a Create PR stands, as its card says it.
OPENING = "Opening"
RENOVATE = "Renovate's run"
ASKS_AGAIN = f"{LABEL} asks again"
ASKED = "Requested a pull request from Renovate."
OPENED = "Renovate has opened its pull request."


def _opening(*lines: str) -> Standing:
    """A Create PR under way, and the step it is at."""

    return Standing(RUNNING, str(dotted(*lines)), word=OPENING)


@dataclass(frozen=True, slots=True)
class ProposeFixCommand:
    """The container and the hardening check whose fix to propose."""

    address: Annotated[
        str,
        Field(pattern=r"^[^:\s]+:[^:\s]+$", max_length=200),
        Describe("Such as docker-host-01:immich."),
    ]
    check: Annotated[str, Field(pattern=r"^[a-z][a-z-]*$", max_length=60), Describe("Such as not-privileged.")]


def fix_press(item: Any, check_id: str) -> Press | None:
    """The press of Fix for ``item``'s unmet ``check_id``, built only where
    ``proposal_of`` makes its proposal, so no press is offered without the
    repository it proposes in."""

    try:
        proposal_of(item, check_id)
    except PolicyError, RecordNotFound:
        return None
    return Press(FIX, {"address": item.address, "check": check_id})


class _Fixing(NamedTuple):
    """A container, and the hardening check its fix would meet."""

    item: Container
    check: str


def _fixing(named: Mapping[str, Any]) -> _Fixing | None:
    item = next((each for each in containers() if each.address == named.get("address")), None)
    return _Fixing(item, named.get("check", "")) if item is not None else None


def _proposing(current: _Fixing) -> Change | Refused:
    """The proposal that meets the check, refused where its fix could not be applied now."""

    spec = proposal_of(current.item, current.check)
    if (held := held_back((current.item,))) is not None:
        return held
    read = {"address": current.item.address, **releasing((current.item,), (spec["path"],))}
    return Change(kind=PROPOSAL_KIND, key="", read=read, declares=(Declaration(spec=spec, anchors=True),), again=True)


def _shown(held: Any) -> ChangePreview:
    """The proposal, and what the release that applies it reaches."""

    fixing = _fixing(held.payload)
    return reaching(compared_with(held), held, (fixing.item,) if fixing else ())


def _held_file(item: Container) -> Managed:
    """The file ``item`` runs from, in the repository HQ proposes its change to."""

    managed = managed_by(item)
    if managed is None:
        raise PolicyError("Its Compose file isn't in a connected repository.")
    return managed


def proposal_of(item: Any, check_id: str) -> dict[str, Any]:
    """The ``github.proposal`` declaration that meets ``check_id`` for ``item``,
    refused where it meets it already, no repository HQ reads holds its
    Compose file, or HQ wrote no edit that meets it."""

    check = next((each for each in STANDARD if each.id == check_id), None)
    if check is None:
        raise RecordNotFound("No hardening check has that id.")
    if item.hardening.state_of(check_id) != Met.UNMET:
        raise PolicyError("That check already passes.")
    managed = _held_file(item)
    fix = item.compose_fix
    edit = fix.edit(check_id)
    if edit is None:
        raise PolicyError("HQ can't fix this check.")
    named = re.sub(r"[^a-z0-9._-]+", "-", f"{managed.app}-{fix.service}-{check_id}".lower()).strip("-.")
    return {
        "repository": managed.repository,
        "path": managed.file,
        "branch": f"{PROPOSAL_BRANCH}{named}",
        "service": fix.service,
        "set": edit.set,
        "remove": list(edit.remove),
        "read_only": list(edit.read_only),
        "title": f"Fix {fix.service}: {lower_first(str(check.unmet))}"[:200],
        "body": "\n".join(f"- {caution}" for caution in edit.cautions)[:4000],
    }


def landing(work: OperationRequest) -> Landing:
    """What a proposal says in git: the keys of the service it sets and removes, its mounts it makes read-only, and what that can break."""

    spec = work.resource.spec if work.resource is not None else {}
    said = (
        ("Service", spec["service"]),
        ("Sets", spec["set"]),
        ("Removes", get_text_list(spec["remove"], "and")),
        ("Makes read-only", get_text_list(spec["read_only"], "and")),
    )
    return Landing(tuple(Move(what=what, after=value) for what, value in said if value), breaks=spec["body"])


@transaction.atomic
def propose_fix(command: ProposeFixCommand, *, consented: Consented, current: _Fixing) -> OperationAsked:
    """Declare the proposal that meets the check and ask the controller to
    open it, handing its merge the file it proposes and the playbook and machines its apply runs."""

    item = current.item
    spec = proposal_of(item, command.check)
    applies = applies_on((item,), (spec["path"],), consented=consented)
    save = partial(save_carried, principal=consent(consented).principal)
    proposal, _ = declare_one(PROPOSAL_KIND, spec, save)
    repository, branch, app = spec["repository"], spec["branch"], _held_file(item).app
    # The update its pull request will be, found again by its branch, and the finding
    # its check raises, whichever page it was pressed on.
    names = {"repository": repository, "branch": branch}
    carries = Carried(names=names, moves=(Move(what=app, settings=True),), on=acted_on((item,)))
    rule = next(each.raised_by for each in STANDARD if each.id == command.check)
    finding = matter_key(rule, machine_node(item.machine.name), item.running.name) if rule else ""
    flow = SEQUENCE.flow(f"{repository}@{branch}", carries, finding, {**applies, "path": spec["path"]})
    return request_step(proposal, OperationRequest.Action.PROPOSE, consented=consented, flow=flow)


def proposed(operation: OperationRequest) -> dict[str, Any]:
    """Once a proposal ended, read its repository again, so its pull request and its checks
    are read; one that opened it waits for those before its merge (``fixes_due``)."""

    if operation.completed_at is not None:
        ask(reads=REPOSITORY_KINDS, subject=named_by(operation).get("repository", ""))
    return {WAITS: "Waits for its checks"} if operation.state == OperationRequest.State.SUCCEEDED else {}


@dataclass(frozen=True, slots=True)
class Fix:
    """The newest press of Fix of one branch, once a proposal of it opened its
    pull request: the press, the commit HQ made there, and why its merge
    was refused, None while nothing refused it."""

    asked: OperationRequest
    head: str
    refused: Standing | None


def fix_in(row: WorkflowInstance) -> Fix | None:
    """The newest press of Fix filed in ``row``, once its proposal opened its
    pull request, with the commit the newest one that committed there made."""

    asked = [each for each in row.runs if each.action == OperationRequest.Action.PROPOSE]
    if not asked or asked[0].state != OperationRequest.State.SUCCEEDED:
        return None
    made = [(each.result or {}).get("status") or {} for each in asked]
    there = (each.get("committed") for each in made if each.get("number") == made[0].get("number"))
    head = next(filter(None, there), "")
    return Fix(asked[0], str(head), refusal(asked[0])) if head else None


def fixes_due() -> None:
    """Merge each fix whose checks passed at the commit HQ made, once for
    its press: asked once a reading of the repositories is stored. A refusal
    is said on its press, which the update shows until it is asked again,
    and ends it: only a new press carries the fix on."""

    for fix in _waiting():
        carry_on(fix.asked, partial(merge_fix, head=fix.head))


def refuse_fixes(said: str) -> None:
    """Refuse the merge of every fix still waiting for its checks, in the words of ``said``."""

    for fix in _waiting():
        go_on(fix.asked, {REFUSED: said})


def _waiting() -> list[Fix]:
    return [fix for fix in map(fix_in, SEQUENCE.open().values()) if fix is not None and waits(fix.asked)]


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            OPEN,
            "Have Renovate open a pull request for an app's pending update.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OpenUpdateCommand,
            open_update,
            addressed=Addressed(
                find=_pending, missing="Renovate has no pending update for that app.", by=("repository", "app")
            ),
            needs=(OPTED_IN,),
            execution_notes=(
                "Ask a run of the app's repository alone.",
                "Where Renovate holds its branch, the run opens it, as if its box on the Dependency Dashboard were ticked.",
                "The run's outcome names the pull request it opened, which comes back with the repository's next read.",
            ),
            label=LABEL,
            wants="have Renovate open an app update's pull request",
            tools=("github_app",),
        ),
        CapabilitySpec(
            FIX,
            "Fix a container's hardening check: open a pull request with the Compose change, then merge and apply it "
            "once its checks pass.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ProposeFixCommand,
            propose_fix,
            addressed=Addressed(find=_fixing, missing="No container found at that address.", by=("address", "check")),
            change=Declares(PROPOSAL_KIND, _proposing),
            waits=every_call,
            shown=_shown,
            execution_notes=(
                RUNS_ITS_PLAYBOOK,
                "Commit that file on a branch of HQ's own and open a pull request into the default branch.",
                "One branch per container and check: asked again, it answers the pull request already open.",
                (
                    "Once every check passes, merge the commit HQ made and apply it where the container runs, each as "
                    "you. A newer head stops it. "
                    f"{WAITS_FOR_SETUP}"
                ),
            ),
            label="Fix a hardening check",
            verb="Fix",
            wants="fix a container's hardening check through a pull request",
            tools=("portainer",),
        ),
    )
