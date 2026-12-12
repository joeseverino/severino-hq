"""Open fix: propose the Compose change that meets a container's hardening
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

from .command_fields import Describe
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound
from .security import Capability
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KINDS
lazy from . import cadence
lazy from .app_update_flow import UPDATE as SEQUENCE
lazy from .app_updates import managed_by
lazy from .capabilities import Consented
lazy from .containers.running import containers
lazy from .containers.standard import STANDARD
lazy from .infrastructure import ManagedResourceCommand, save_managed_resource, suggest_key
lazy from .resource_operations import THEN, OperationAsked, OperationCommand, request_proposal
lazy from .standards import Standing

OPEN_FIX = "container.hardening.open"
# What its button says: it opens the pull request of the fix.
LABEL = "Open fix"


@dataclass(frozen=True, slots=True)
class ProposeFixCommand:
    """The container and the hardening check whose fix to propose."""

    address: Annotated[
        str, Field(pattern=r"^[^:\s]+:[^:\s]+$", max_length=200), Describe("The container, as `machine:container`.")
    ]
    check: Annotated[
        str, Field(pattern=r"^[a-z][a-z-]*$", max_length=60), Describe("The check it fails, by its id.")
    ]


def proposal_of(item: Any, check_id: str) -> dict[str, Any]:
    """The ``github.proposal`` declaration that meets ``check_id`` for ``item``,
    refused where it meets it already, no repository HQ reads holds its
    Compose file, or HQ wrote no edit that meets it."""

    check = next((each for each in STANDARD if each.id == check_id), None)
    if check is None:
        raise RecordNotFound("No hardening check has that id.")
    if item.posture.state_of(check_id) != Standing.UNMET:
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

    cadence.ask(reads=REPOSITORY_KINDS, subject=str(then.get("repository", "")))
    return {}


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            OPEN_FIX,
            "Propose the Compose change that meets a container's hardening check as a pull request, to approve as "
            "an app update.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ProposeFixCommand,
            propose_fix,
            execution_notes=(
                "Refuse a check it meets, one HQ writes no change for, or a container whose Compose file no "
                "repository HQ reads holds.",
                "Declare the proposal and ask the controller to open it: one commit of that file on a branch of "
                "HQ's own, and a pull request into the default branch.",
                "One branch per container and check: asked again, it answers the pull request already open.",
                "The pull request is approved and applied as an app update.",
            ),
            label=LABEL,
            wants="propose a container's hardening fix as a pull request",
        ),
    )
