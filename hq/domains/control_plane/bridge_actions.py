"""What the controller may ask of HQ, one function per bridge action.

Every action is declared once, in ``ACTIONS``: its name and the function that
runs it. ``WORKER_ACTIONS`` are the four HQ's playbook worker's own socket
serves, held to its lane as the controller's are to theirs, and
``EVENTS_ACTIONS`` the one the event readers' socket serves. The contract (``bridge_contract``) states each action's parameters
and whether it carries a payload; the bridge application parses a request
against that and calls the function with the result, so an action never reads
a request itself.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Annotated, Any, final

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError as PydanticError
from pydantic.fields import FieldInfo

from hq.domains.analytics.services import analytics_plan, record_analytics
from hq.domains.control_plane.connection_shapes import READ_PROFILE
from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND, SOURCE_KIND
from hq.platform.application.cadence import note_automation, note_controller, pass_due
from hq.platform.application.certificates import material_for
from hq.platform.application.contracts import DOTTED_NAME
from hq.platform.application.controller import (
    ControllerReport,
    claim_next_operation,
    controller_registry,
    peek_next_operation,
    renew_operation,
    report_operation,
    schedule_automatic_operations,
    waiting_profiles,
)
from hq.platform.application.glance_refresh import dashboard_refresh_plan, record_dashboard_observations
from hq.platform.application.inbound import apply_events
from hq.platform.application.inbound_events import InboundBatch
from hq.platform.application.infrastructure import controller_contract
from hq.platform.application.input_errors import pydantic_refusal
from hq.platform.application.inventory import record_connections, record_step_failures
from hq.platform.application.outbound_work import run_for_host
from hq.platform.application.record_errors import CertificateError
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.sealing import Sealed, sealer
from hq.platform.application.security import Principal, internal_principal
from hq.platform.application.sweep import record_sweep
from hq.platform.application.sweep_verdict import begin
from hq.platform.application.work_runs import RunProgress
lazy from hq.domains.control_plane.bridge_contract import violation

Parameters = Mapping[str, Any]
Run = Callable[[Parameters, Any], Any]

# How long a claim leases its work when the controller names no length.
LEASE_SECONDS = 300
type LeaseSeconds = Annotated[
    int,
    Field(
        ge=30,
        le=3600,
        description="How long a claimed operation is leased, in seconds. The controller "
        "sends the default; HQ applies it when none is sent.",
        json_schema_extra={"default": LEASE_SECONDS},
    ),
]


@cache
def _adapter(message: Any) -> TypeAdapter[Any]:
    return TypeAdapter(message)


class Query(BaseModel):
    """An action's query parameters, each member one parameter by its alias."""

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def parameters(cls) -> dict[str, FieldInfo]:
        """Each member by the name the query gives it."""

        return {field.alias or name: field for name, field in cls.model_fields.items()}


class Reporting(Query):
    controller_id: str = Field(alias="controller-id", description="The reporting controller.")


class Operating(Reporting):
    operation: str = Field(description="Operation id.")


class Renewing(Operating):
    lease_seconds: LeaseSeconds = Field(
        LEASE_SECONDS, alias="lease-seconds", description="Lease length in seconds, from now."
    )


class Capable(Query):
    capability: list[str] = Field([], description="A kind:action the controller can perform.")


class Claiming(Reporting):
    lease_seconds: LeaseSeconds = Field(LEASE_SECONDS, alias="lease-seconds", description="Lease length in seconds.")
    capability: list[str] = Field([], description="A kind:action the controller can perform.")
    profile: str = Field(
        "",
        max_length=160,
        pattern=DOTTED_NAME.pattern,
        description="The privilege profile of the logins the claiming automation worker holds, the read "
        "profile when it names none: it is offered that profile's playbook runs alone.",
    )
    attempt: str = Field(
        "",
        max_length=64,
        description="The claimant's name for this claim. A claim retried with the same name is "
        "answered the operation it already leased.",
    )


class Profiles(Query):
    profile: list[str] = Field([], description="A privilege profile the host runs a playbook worker for.")


class Resource(Query):
    resource: str = Field(description="Managed resource key.")


class Job(Query):
    name: str = Field(description="The scheduled work, as HQ declares it.")


# Who a controller's report is recorded under, in the audit trail.
CONTROLLER = "controller"
# The records whose work only HQ's playbook worker claims, renews and reports,
# and only on its own socket: a playbook's runs and the source's scans.
AUTOMATION_KINDS = frozenset({OPERATION_KIND, SOURCE_KIND})


def _capabilities(parameters: Parameters) -> tuple[tuple[str, str], ...]:
    parsed = tuple(tuple(value.split(":", 1)) for value in parameters["capability"])
    if any(len(item) != 2 or not all(item) for item in parsed):
        raise ValueError("Capabilities must use kind:action.")
    return tuple((kind, action) for kind, action in parsed)


@dataclass(frozen=True, slots=True)
class Lane:
    """Whose queued work a bridge socket's caller claims, renews and reports:
    the automation kinds' on the worker's socket, every other kind's on the
    controller's. The socket a call arrives on decides it, never the call."""

    automation: bool

    def holds(self, kind: str) -> bool:
        return (kind in AUTOMATION_KINDS) == self.automation

    def operation(self, operation_id: str) -> str:
        """``operation_id``, refused as not found unless its record's kind is this lane's."""

        try:
            kind = OperationRequest.objects.filter(pk=operation_id).values_list("resource__kind", flat=True).first()
        except ValueError, ValidationError:
            kind = None
        if kind is None or not self.holds(kind):
            raise ValueError(f"Operation {operation_id!r} was not found.")
        return operation_id


CONTROLLER_LANE = Lane(automation=False)
WORKER_LANE = Lane(automation=True)


def _claim(lane: Lane) -> Run:
    def run(parameters: Parameters, payload: Any) -> Any:
        # Every applying pass claims before any work that could end it early,
        # and neither a preflight nor a glance pass does: so a claim on the
        # controller's socket is the controller arriving, as the host's
        # pass-due ask is when no pass runs. A glance pass runs when a person asks, and counted, it
        # would hide a controller that had stopped. One on the worker's socket
        # is HQ's playbook worker arriving instead.
        del payload
        capabilities = _capabilities(parameters)
        refused = next((kind for kind, _action in capabilities if not lane.holds(kind)), None)
        if refused is not None:
            raise ValueError(f"This socket claims no {refused} work.")
        # The worker's socket is every profile's worker's, so the claim says
        # whose; the logins it holds are what bound it.
        profile = (parameters["profile"] or READ_PROFILE) if lane.automation else None
        if profile is not None:
            note_automation(profile)
        else:
            note_controller()
        return claim_next_operation(
            parameters["controller-id"],
            lease_seconds=parameters["lease-seconds"],
            capabilities=capabilities,
            attempt=parameters["attempt"] or "",
            profile=profile,
        )

    return run


def _renew(lane: Lane) -> Run:
    def run(parameters: Parameters, payload: Any) -> Any:
        # Held to the contract's ``RunProgress`` before it arrives here.
        return renew_operation(
            lane.operation(parameters["operation"]),
            controller_id=parameters["controller-id"],
            lease_seconds=parameters["lease-seconds"],
            events=payload.get("events"),
        )

    return run


# What HQ's playbook worker claims: a playbook's runs and the tries of the
# logins they play as, and the source's scans.
WORKER_WORK = (
    (OPERATION_KIND, OperationRequest.Action.RUN),
    (OPERATION_KIND, OperationRequest.Action.TRY_LOGINS),
    (SOURCE_KIND, OperationRequest.Action.SCAN),
)


def _waiting(parameters: Parameters, payload: Any) -> Any:
    # The host asks before it starts any profile's worker, an idle pass
    # included, so the ask is each of its workers arriving.
    del payload
    profiles = tuple(parameters["profile"])
    for profile in profiles:
        note_automation(profile)
    return {"ok": True, "profiles": waiting_profiles(profiles, capabilities=WORKER_WORK)}


def _peek(parameters: Parameters, payload: Any) -> Any:
    del payload
    return peek_next_operation(capabilities=_capabilities(parameters))


def _export(parameters: Parameters, payload: Any) -> Any:
    del payload
    try:
        resource = ManagedResource.objects.get(key=parameters["resource"])
    except ManagedResource.DoesNotExist as exc:
        raise ValueError("Managed resource was not found.") from exc
    return controller_contract(resource)


def _material(parameters: Parameters, payload: Any) -> Any:
    # Its own action rather than a field on the contract: `export` answers
    # with a contract, and a stored private key, sealed to the controller, is
    # read only by the call that asks for it by name.
    del payload
    try:
        return material_for(parameters["resource"])
    except CertificateError as exc:
        raise ValueError(str(exc)) from exc


@final
class Admitted(Sealed):
    """A controller the bridge admitted, the only thing a controller report's writer takes (``sealing``).

    A report's writer asks nobody's permission: the bridge decided at
    admission. Only ``_reports`` holds the seal, so no other door has a value
    to hand a writer, and the controller each row is stored against comes from
    here, never from the caller.
    """

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Admission:
    """What an ``Admitted`` carries: the controller, and HQ itself as who
    records its report, since nobody acts on the controller's behalf."""

    controller_id: str
    principal: Principal


def _reports(*writers: Callable[..., Any]) -> tuple[tuple[Run, ...], Callable[[Admitted], Admission]]:
    """Each report's action, handing its writer the bridge's admission, and the unsealer that reads one."""

    seal, unseal = sealer(Admitted, Admission)

    def recorded(record: Callable[..., Any]) -> Run:
        def run(parameters: Parameters, payload: Any) -> Any:
            admitted = seal(Admission(parameters["controller-id"], internal_principal(CONTROLLER)))
            return record(payload, admitted=admitted)

        return run

    return tuple(recorded(writer) for writer in writers), unseal


(_sweep, _connections, _steps, _analytics, _glance), admission = _reports(
    record_sweep, record_connections, record_step_failures, record_analytics, record_dashboard_observations
)


def _analytics_plan(parameters: Parameters, payload: Any) -> Any:
    del parameters
    return analytics_plan(payload)


def _sweep_due(parameters: Parameters, payload: Any) -> Any:
    del payload
    return begin(parameters["controller-id"])


def _pass_due(parameters: Parameters, payload: Any) -> Any:
    # The host asks before every applying pass, an idle one included, so the
    # ask is the controller arriving, as its claim is once a pass runs.
    del parameters, payload
    note_controller()
    reason = pass_due()
    return {"ok": True, "due": bool(reason), "reason": reason}


def _glance_plan(parameters: Parameters, payload: Any) -> Any:
    del payload
    return dashboard_refresh_plan(parameters["controller-id"])


def _registry(parameters: Parameters, payload: Any) -> Any:
    del parameters, payload
    return controller_registry()


def _job(parameters: Parameters, payload: Any) -> Any:
    del payload
    return run_for_host(parameters["name"])


def _events(parameters: Parameters, payload: Any) -> Any:
    # Held to the contract's ``InboundBatch`` before it arrives here.
    del parameters
    return apply_events(payload)


def _schedule(parameters: Parameters, payload: Any) -> Any:
    del payload
    return schedule_automatic_operations(parameters["controller-id"])


def _report(lane: Lane) -> Run:
    def run(parameters: Parameters, payload: Any) -> Any:
        # Held to the contract's ``ControllerReport`` before it arrives here.
        return report_operation(
            lane.operation(parameters["operation"]),
            ControllerReport(**payload),
            controller_id=parameters["controller-id"],
        )

    return run


@dataclass(frozen=True, slots=True)
class Action:
    """One thing the controller may ask: its path, what it takes and answers,
    and what a person calls its asking, the title of every audit row written
    while it runs (``audit_words.title_of``). The contract's paths are emitted
    from these (``bridge_registry.paths``).

    A message is a type, or the name of a component ``bridge_base.json``
    still writes, or a list of one such name for an array of it.
    """

    name: str
    title: str
    run: Run
    summary: str
    answer: Any
    query: type[Query] = Query
    body: Any = None

    def refusal(self, payload: Any) -> str | None:
        """Why ``payload`` is not this action's, in words; None when it is."""

        if isinstance(self.body, (str, list)):
            return violation(self.name, payload)
        try:
            _adapter(self.body).validate_json(json.dumps(payload), strict=True)
        except PydanticError as exc:
            return pydantic_refusal(f"The {self.name} payload", exc.errors()).message
        return None


def _queue(lane: Lane) -> tuple[Action, ...]:
    """The three actions that lease queued work and end it, held to ``lane``."""

    return (
        Action(
            "claim",
            "The controller took the next queued work",
            _claim(lane),
            "Lease the next compatible operation.",
            "Pending",
            Claiming,
        ),
        Action(
            "renew",
            "A worker said how far it is on queued work",
            _renew(lane),
            "Extend a claimed operation's lease, say whether to go on, and hold a run's tasks so far.",
            "Renewal",
            Renewing,
            RunProgress,
        ),
        Action(
            "report",
            "The controller said how queued work ended",
            _report(lane),
            "Report an operation's result.",
            "Acknowledgement",
            Operating,
            "ControllerReport",
        ),
    )


# The controller's socket: the whole contract.
ACTIONS: tuple[Action, ...] = (
    *_queue(CONTROLLER_LANE),
    Action(
        "peek",
        "The controller looked for queued work",
        _peek,
        "Read the next compatible operation without leasing it.",
        "Pending",
        Capable,
    ),
    Action(
        "export",
        "The controller read what a record declares",
        _export,
        "The contract for one resource.",
        "Contract",
        Resource,
    ),
    Action(
        "schedule",
        "The controller queued the automatic work",
        _schedule,
        "Queue the operations the contracts call for.",
        "Acknowledgement",
        Reporting,
    ),
    Action(
        "material",
        "The controller fetched a certificate's key",
        _material,
        "Certificate material for one resource, its key sealed.",
        "Material",
        Resource,
    ),
    Action(
        READINGS_ACTION,
        "The controller read what exists",
        _sweep,
        "Record one sweep.",
        "Acknowledgement",
        Reporting,
        "Inventory",
    ),
    Action(
        "connections",
        "The controller said what it can reach",
        _connections,
        "Record the connections this controller carries.",
        "Acknowledgement",
        Reporting,
        ["ConnectionRecord"],
    ),
    Action(
        "steps",
        "The controller said what it could not finish",
        _steps,
        "Record the work one pass could not finish.",
        "Acknowledgement",
        Reporting,
        ["StepFailure"],
    ),
    Action(
        "analytics",
        "The controller sent site analytics",
        _analytics,
        "Record site analytics.",
        "Acknowledgement",
        Reporting,
        "AnalyticsReadings",
    ),
    Action(
        "analytics-plan",
        "The controller asked which analytics to read",
        _analytics_plan,
        "The window to read for each site.",
        "AnalyticsPlan",
        body=["AnalyticsSiteIdentity"],
    ),
    Action(
        "sweep-due",
        "The controller asked which readings are due",
        _sweep_due,
        "Whether to sweep now, and why.",
        "SweepVerdict",
        Reporting,
    ),
    Action(
        "pass-due",
        "The controller's host asked whether a pass is due",
        _pass_due,
        "Say whether a controller pass would find anything to do now, and why.",
        "PassDue",
    ),
    Action(
        "glance-plan",
        "The controller asked which panels to refresh",
        _glance_plan,
        "The dashboard panels to refresh.",
        "GlancePlan",
        Reporting,
    ),
    Action(
        "glance",
        "The controller refreshed the dashboard",
        _glance,
        "Record dashboard observations.",
        "Acknowledgement",
        Reporting,
        "GlanceObservations",
    ),
    Action(
        "registry",
        "The controller read what each provider declares",
        _registry,
        "The provider declarations the controller acts on.",
        "ControllerRegistry",
    ),
    Action(
        "job",
        "The controller ran scheduled work",
        _job,
        "Do one piece of scheduled work to its end, as a job.",
        "JobOutcome",
        Job,
    ),
)
# HQ's playbook worker's socket: its claim, renewal and report, and the host's
# ask of which profiles' workers to start, and nothing else.
WORKER_ACTIONS: tuple[Action, ...] = (
    *_queue(WORKER_LANE),
    Action(
        "waiting",
        "The automation host asked which workers have work",
        _waiting,
        "Name which of the host's worker profiles have queued work their claim would take.",
        "Waiting",
        Profiles,
    ),
)
# The socket the listener and the Docker watcher tell HQ of events on, and
# nothing else: what either can ask is that HQ read again.
EVENTS_ACTIONS: tuple[Action, ...] = (
    Action(
        "events",
        "The listener said what happened outside",
        _events,
        "Record the events a source reports, and ask for the readings they make due.",
        "Acknowledgement",
        body=InboundBatch,
    ),
)
# Every action by name, whichever sockets serve it.
DECLARED = {action.name: action for action in (*ACTIONS, *WORKER_ACTIONS, *EVENTS_ACTIONS)}
