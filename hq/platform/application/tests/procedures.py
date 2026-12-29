"""Synthetic ``example.*`` procedures, adopted for a test, and the machines HQ knows as they run."""

from collections.abc import Mapping
from itertools import count
from typing import Any
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
from hq.platform.core.example_estate import automation as estate

from .. import automation_adoption
from ..automation_inputs import AdoptedInput, InputBound
from ..automation_manifest import ProcedureTerms
from ..automation_procedures import AdoptedProcedure
from ..automation_sources import propose
from ..cadence import note_automation
from ..machines import Machine

REVISION = "0123456789abcdef0123456789abcdef01234567"
NEXT_REVISION = "89abcdef0123456789abcdef0123456789abcdef"
FIRST, SECOND = "1" * 40, "2" * 40
# The repository the host's configuration names as the source, as the
# worker reports it (``hq_runner/tests/remote.py``).
SOURCE = "example/automation"
RESTART = "example.service_restart"
RESTART_RUN = f"automation.{RESTART}.run"
RESTART_KEY = "automation-example-service_restart"
APP, DB, EDGE = "app.example.com", "db.example.com", "edge.example.com"
_SUPPLIES = count()


def text(pattern: str, longest: int, description: str = "An example input.", **terms: Any) -> AdoptedInput:
    """A text input a run must be given, held to ``pattern`` and ``longest``."""

    bound = InputBound(pattern=pattern, max_length=longest)
    return AdoptedInput(**{"type": "str", "required": True, "description": description, "bound": bound, **terms})


def manifest(**fields: Any) -> AdoptedProcedure:
    return AdoptedProcedure(
        **{
            "id": RESTART,
            "revision": REVISION,
            "playbook": "playbooks/service_restart.yml",
            "title": "Restart a service",
            "inputs": {"service": text(r"^.+$", 60, "The service to restart.")},
            "files": {},
            "shared": {},
            "target_kinds": ("machine",),
            "privilege": None,
            "effect": "infrastructure_change",
            "timeout_seconds": 300,
            "preconditions": ("The service is installed on the machine.",),
            "verification": ("The service answers its health check.",),
            "recovery": ("Start the service by hand if it stays down.",),
            "retry": "observe_first",
            **fields,
        }
    )


# The one input of a playbook that applies a commit.
AT_REVISION = {"revision": text(r"^[0-9a-f]{40}$", 40)}
# The machine whose restart waits, as the controller that runs on it reports it.
MACHINE = "example-box"
_READS: dict[str, Any] = {
    "effect": "read",
    "retry": "safe",
    "inputs": {},
    "investigates": ("reboot-pending",),
}
# The playbooks of a machine's restart, of a fix pressed from a finding, and of one HQ previews at each head.
AT_TIME = {"restart_schedule_at": text(r"^([01][0-9]|2[0-3]):[0-5][0-9]$", 5)}
SCHEDULE = manifest(id="example.restart_schedule", inputs=AT_TIME, fixes=("reboot-pending",))
READY = manifest(id="example.reboot_readiness", **_READS)
BACK = manifest(id="example.reboot_verify", readings=("host.boot",), **_READS)
FREE = manifest(id="example.free_space", inputs={}, fixes=("filesystem-nearly-full",))
HOST_APPLY = manifest(
    id="example.host_apply", playbook="playbooks/host.yml", inputs=AT_REVISION, hosts=(APP, MACHINE), previews_head=True
)


def reported(adopted: AdoptedProcedure) -> dict[str, Any]:
    """``adopted`` as the worker's scan of its commit reports it."""

    name = adopted.id.partition(".")[2]
    terms = adopted.model_dump(mode="json", include=set(ProcedureTerms.model_fields))
    inputs = {key: each.bound.model_dump() for key, each in adopted.inputs.items() if each.bound is not None}
    options = {
        key: each.model_dump(mode="json", exclude={"bound"}, exclude_defaults=True)
        for key, each in adopted.inputs.items()
    }
    return estate.procedure(
        name,
        name,
        {**terms, "inputs": inputs},
        playbook=adopted.playbook,
        title=adopted.title,
        preconditions=list(adopted.preconditions),
        verification=list(adopted.verification),
        argument_spec={"options": options},
    )


def procedure(
    name: str,
    *,
    effect: str = "read",
    description: str = "The service.",
    options: Mapping[str, Any] | None = None,
    **declared: Any,
) -> dict[str, Any]:
    """One procedure as the worker's scan reports it, its sidecar declaring
    ``declared``, whose one input is a service unless ``options`` says others."""

    service = {"type": "str", "choices": ["web", "db"], "default": "web", "description": description}
    writes = effect != "read"
    return estate.procedure(
        name,
        name,
        {
            "id": f"example.{name}",
            "effect": effect,
            "timeout_seconds": 60,
            "retry": "never" if writes else "safe",
            "recovery": ["Look at the machine."],
            **declared,
        },
        title=f"The {name} procedure",
        preconditions=["The service is installed."] if writes else [],
        verification=["The service answers."] if writes else [],
        argument_spec={"options": {"service": service} if options is None else options},
    )


def catalog(*procedures: dict[str, Any], revision: str = FIRST, **found: Any) -> dict[str, Any]:
    """A commit holding ``procedures`` as the worker reports it."""

    # The worker logs in to the one machine as each profile its procedures run as.
    profiles = [(each["declaration"] or {}).get("privilege") or "read" for each in procedures]
    reaches = [{"machine": APP, "profile": profile} for profile in profiles]
    return estate.catalog(procedures, revision, **{"repository": SOURCE, "reaches": reaches, **found})


def scan_found(found: Mapping[str, Any]) -> SourceProposal:
    """What a scan of the source found, as the worker reports it (``catalog``)."""

    source, _new = ManagedResource.objects.get_or_create(key="example-source", defaults={"kind": OPERATION_KIND})
    scan = OperationRequest.objects.create(
        resource=source,
        action=OperationRequest.Action.SCAN,
        state=OperationRequest.State.SUCCEEDED,
        completed_at=timezone.now(),
        idempotency_key=found["revision"],
    )
    return propose(scan, dict(found))


def commits_scanned(files: Mapping[str, Mapping[str, str]], **found: Any) -> None:
    """The scan of each commit, its files by their object ids, and what else each ``found``."""

    for revision, held in files.items():
        named = [{"path": path, "object": name} for path, name in held.items()]
        scan_found(catalog(revision=revision, files=named, **found))


def adopted(*procedures: AdoptedProcedure) -> None:
    """HQ with ``procedures`` alone adopted, each with its record."""

    from hq.platform.core import bindings

    from ..security import internal_principal

    # A digest of its own, as a scanned catalog has, so what is derived
    # per catalog is derived again, its records among it.
    AdoptedCatalog.objects.create(
        branch="main",
        revision=REVISION,
        procedures=[each.model_dump(mode="json") for each in procedures],
        digest=f"supplied {next(_SUPPLIES)}",
    )
    automation_adoption.catch_up()
    hq = internal_principal("controller")
    with bindings.audit_operation(operation=automation_adoption.ADOPT, principal=hq):
        automation_adoption.derive_records(principal=hq)


class Supply:
    """Procedures adopted for one test and the machines it knows, changeable mid-test.

    The machines replace ``machine_catalog``'s reading of HQ's facts, which a
    run resolves its hosts through, and the worker reaches each of them as
    every profile the procedures name, unless ``reaches`` says otherwise. The
    worker has just arrived, so a run asked for is taken.
    """

    def __init__(self, test: TestCase, *procedures: AdoptedProcedure) -> None:
        from ..automation_runs import READ_PROFILE
        from ..playbook_reach import login_profile

        self.machines: tuple[Machine, ...] = (Machine(APP), Machine(DB), Machine(EDGE))
        self.reaches: frozenset[tuple[str, str]] | None = None
        test.addCleanup(automation_adoption.forget)
        self(*procedures)
        for profile in {READ_PROFILE, *(login_profile(each) for each in self.procedures)}:
            note_automation(profile)
        for name, supplied in (("machine_catalog", lambda: self.machines), ("runner_reaches", self._reaches)):
            patcher = patch(f"hq.platform.application.playbook_reach.{name}", side_effect=supplied)
            patcher.start()
            test.addCleanup(patcher.stop)

    @property
    def procedures(self) -> tuple[AdoptedProcedure, ...]:
        return tuple(automation_adoption.operation_registry().values())

    def __call__(self, *procedures: AdoptedProcedure) -> None:
        adopted(*procedures)

    def know(self, *machines: Machine) -> None:
        self.machines = machines

    def reach(self, *reaches: tuple[str, str]) -> None:
        """The worker's logins, each a machine and a profile, and no others."""

        self.reaches = frozenset(reaches)

    def _reaches(self) -> frozenset[tuple[str, str]]:
        from ..playbook_reach import login_profile

        if self.reaches is not None:
            return self.reaches
        profiles = {login_profile(each) for each in self.procedures}
        return frozenset((machine.name, profile) for machine in self.machines for profile in profiles)


def run_payload(*hosts: str, service: str = "web", **fields: Any) -> dict[str, Any]:
    return {"hosts": list(hosts or (APP,)), "parameters": {"service": service}, **fields}


APPROVER = "example-owner"


def approved_run(
    test: TestCase, payload: dict[str, Any], *, principal: Any, key: str, name: str = RESTART_RUN
) -> dict[str, Any]:
    """The run an agent asked for, once a person approved it: the only way an
    agent's change reaches the automation worker. Answers what the run's
    command answered."""

    from django.contrib.auth import get_user_model

    from ..approvals import APPROVE
    from ..capabilities import run_capability
    from ..security import web_principal
    from .consent import pressed

    held = run_capability(name, payload, principal=principal, idempotency_key=key).answer
    test.assertEqual(held.get("status"), "awaiting_approval", held)
    person, _ = get_user_model().objects.get_or_create(username=APPROVER)
    return pressed(APPROVE, approval_id=held["approval"]["id"], principal=web_principal(person))["result"]
