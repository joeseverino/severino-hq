"""The presses that have an app update's pull request opened.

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

Open fix: propose the Compose change that meets a container's hardening
check as a pull request, which then goes through the app update's own
approve and apply (``app_update_flow.UPDATE``), so a person's approval stays
the gate.

The press declares a ``github.proposal`` record and asks the controller's
``propose`` of it (``controller/providers/github_propose.go``). Its security
properties: the press is a capability under the same consent and audit as
every other; the edit is HQ's own (``containers.hardening``) and names only
the service and the file the container runs from, in the repository
``managed_by`` finds; the controller writes only that file, on a branch of
HQ's own under ``PROPOSAL_BRANCH``, in a repository HQ's update plan names,
under a token for that repository alone. One branch per container and check,
so asking again answers the pull request already open.
"""

import re
from dataclasses import dataclass
from typing import Annotated, Any

from django.db import transaction
from pydantic import Field

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.github import PROPOSAL_BRANCH, PROPOSAL_KIND
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KINDS
lazy from hq.domains.jobs.models import JobState

from .app_update_approval import App, Holder
from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound
from .security import Capability
lazy from .app_update_flow import UPDATE as SEQUENCE
lazy from .app_updates import UpdateKind, managed_by, of_app, update_state
lazy from .asks import DONE, FAILED, RUNNING, Asked, AskedAnswer, Standing
lazy from .cadence import ask, controller_standing
lazy from .capabilities import Consented
lazy from .containers.running import containers
lazy from .containers.standard import STANDARD
lazy from .dependency_updates import Branch, asked_at, last_run, request_open
lazy from .infrastructure import ManagedResourceCommand, save_managed_resource, suggest_key
lazy from .labels import dotted
lazy from .refusal_status import RefusalEnvelope
lazy from .resource_operations import THEN, OperationAsked, OperationCommand, request_proposal
lazy from .standards import Standing as Met
lazy from .ui import ended

OPEN = "app_update.open"
# What its button says: it has a pull request made, where "Open" opens a page.
LABEL = "Create PR"
OPEN_FIX = "container.hardening.open"
# What its button says: it opens the pull request of the fix.
FIX_LABEL = "Open fix"


@dataclass(frozen=True, slots=True)
class OpenUpdateCommand:
    """The app whose update Renovate is to open."""

    repository: Holder
    app: App


@transaction.atomic
def open_update(command: OpenUpdateCommand) -> AskedAnswer | RefusalEnvelope:
    """Ask a run of the app's repository that opens the branch Renovate holds it under."""

    states = [state for item in of_app(command.repository, command.app) if (state := update_state(item)) is not None]
    # Asked again while it is under way, or once Renovate opened it, it is
    # the same request: answered with where it stands, never refused.
    if under_way := next((state.pull for state in states if state.pull and state.pull.live), None):
        return Asked(under_way, message=ended(f"Already asked. {dotted(under_way.label, under_way.note)!s}")).answer()
    held = next((state.branch for state in states if state.kind is UpdateKind.HELD and state.branch), None)
    if held is None:
        if {state.kind for state in states} & {UpdateKind.OPEN, UpdateKind.MERGED}:
            return Asked(Standing(DONE, OPENED), message=OPENED).answer()
        raise RecordNotFound("Renovate has no pending update for that app.")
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
    return _opening(f"Renovate opened pull request #{branch.pull_request}", "HQ reads it next")


# How a Create PR stands, as its card says it.
OPENING = "Opening"
RENOVATE = "Renovate's run"
ASKS_AGAIN = f"{LABEL} asks again"
ASKED = "Renovate is asked to open its pull request."
OPENED = "Renovate has opened its pull request."


def _opening(*lines: str) -> Standing:
    """A Create PR under way, and the step it is at."""

    return Standing(RUNNING, str(dotted(*lines)), word=OPENING)


@dataclass(frozen=True, slots=True)
class ProposeFixCommand:
    """The container and the hardening check whose fix to propose."""

    address: Annotated[
        str, Field(pattern=r"^[^:\s]+:[^:\s]+$", max_length=200), Describe("The container, as `machine:container`.")
    ]
    check: Annotated[str, Field(pattern=r"^[a-z][a-z-]*$", max_length=60), Describe("The check it fails, by its id.")]


def proposal_of(item: Any, check_id: str) -> dict[str, Any]:
    """The ``github.proposal`` declaration that meets ``check_id`` for ``item``,
    refused where it meets it already, no repository HQ reads holds its
    Compose file, or HQ wrote no edit that meets it."""

    check = next((each for each in STANDARD if each.id == check_id), None)
    if check is None:
        raise RecordNotFound("No hardening check has that id.")
    if item.posture.state_of(check_id) != Met.UNMET:
        raise PolicyError("It meets that check already.")
    managed = managed_by(item)
    if managed is None:
        raise PolicyError("No repository HQ reads holds its Compose file, so HQ has nowhere to propose the fix.")
    hardening = item.hardening
    edit = hardening.edit(check_id)
    if edit is None:
        raise PolicyError("HQ cannot write the change that meets it.")
    named = re.sub(r"[^a-z0-9._-]+", "-", f"{managed.app}-{hardening.service}-{check_id}".lower()).strip("-.")
    return {
        "repository": managed.repository,
        "path": managed.file,
        "branch": f"{PROPOSAL_BRANCH}{named}",
        "service": hardening.service,
        "set": edit.set,
        "remove": list(edit.remove),
        "title": f"{check.label}: {hardening.service}"[:200],
        "body": "\n".join(f"- {caution}" for caution in edit.cautions)[:4000],
    }


@transaction.atomic
def propose_fix(command: ProposeFixCommand, *, consented: Consented) -> OperationAsked:
    """Declare the proposal that meets the check and ask the controller to open it."""

    item = next((each for each in containers() if each.address == command.address), None)
    if item is None:
        raise RecordNotFound("HQ reads no container at that address.")
    spec = proposal_of(item, command.check)
    current = (
        ManagedResource.objects.select_for_update()
        .filter(kind=PROPOSAL_KIND, spec__repository=spec["repository"], spec__branch=spec["branch"])
        .first()
    )
    key = current.key if current else suggest_key(PROPOSAL_KIND, spec)
    save_managed_resource(
        ManagedResourceCommand(key=key, kind=PROPOSAL_KIND, spec=spec),
        consented=consented,
        current_key=key if current else None,
    )
    then = {THEN: SEQUENCE.then(repository=spec["repository"])}
    return request_proposal(OperationCommand(), consented=consented, current_key=key, carries=then)


def proposed(_operation: Any, then: dict[str, Any]) -> dict[str, Any]:
    """Once a proposal ended, read its repository again, so the pull request
    it opened is an update to approve."""

    ask(reads=REPOSITORY_KINDS, subject=str(then.get("repository", "")))
    return {}


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            OPEN,
            "Have Renovate open a pull request for an app's pending update.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OpenUpdateCommand,
            open_update,
            execution_notes=(
                "Refuse an app Renovate holds no branch of and has opened no pull request for.",
                "Ask a run of the app's repository alone.",
                "Where Renovate holds its branch, the run opens it, as if its box on the Dependency Dashboard were ticked.",
                "The run's outcome names the pull request it opened, which comes back with the repository's next read.",
            ),
            label=LABEL,
            wants="have Renovate open an app update's pull request",
        ),
        CapabilitySpec(
            OPEN_FIX,
            "Propose the Compose change that meets a container's hardening check as a pull request, to approve as "
            "an app update.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ProposeFixCommand,
            propose_fix,
            execution_notes=(
                "Refuse a met check, one HQ writes no change for, or a Compose file no repository holds.",
                "Commit that file on a branch of HQ's own and open a pull request into the default branch.",
                "One branch per container and check: asked again, it answers the pull request already open.",
                "The pull request is approved and applied as an app update.",
            ),
            label=FIX_LABEL,
            wants="propose a container's hardening fix as a pull request",
        ),
    )
