"""What the controller may ask of HQ, one function per bridge action.

Every action is declared once, in ``ACTIONS``: its name and the function that
runs it. ``WORKER_ACTIONS`` are the four HQ's playbook worker's own socket
serves, held to its lane as the controller's are to theirs, and
``EVENTS_ACTIONS`` the two the event readers' socket serves. The contract (``bridge_contract``) states each action's parameters
and whether it carries a payload; the bridge application parses a request
against that and calls the function with the result, so an action never reads
a request itself.
"""

import json
import logging
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from typing import Annotated, Any, Literal, NotRequired, Required, TypedDict, final

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError as PydanticError
from pydantic.fields import FieldInfo

from hq.domains.analytics.contracts import AnalyticsPlan, AnalyticsReadings, AnalyticsSiteIdentity
from hq.domains.analytics.services import analytics_plan, record_analytics
from hq.domains.control_plane.bridge_names import ConnectionProvider, ResourceKind
from hq.domains.control_plane.connection_shapes import READ_PROFILE
from hq.domains.control_plane.glance_shapes import GlanceObservations, GlancePlan
from hq.domains.control_plane.models import InboundSource, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND, SOURCE_KIND
from hq.domains.control_plane.provider_adapters.caddy import PublishInput
from hq.domains.control_plane.provider_adapters.github import MergeInput, ProposeInput, SaveInput, WriteInput
from hq.domains.control_plane.provider_adapters.github_account import (
    AccountInput,
    GitHubAuthor,
    GitHubGrantAnswer,
    GitHubGrantKept,
)
from hq.domains.control_plane.provider_adapters.pocket_id import Callbacks
from hq.domains.control_plane.provider_adapters.portainer import StopInput
from hq.domains.control_plane.provider_adapters.tls import CertificateRenewal
from hq.domains.control_plane.provider_spec import ControllerVerification
from hq.domains.control_plane.secret_shapes import struck, verified_tokens
from hq.platform.application import refused_reports
from hq.platform.application.automation_logins import LoginsInput
from hq.platform.application.automation_runs import RunInput
from hq.platform.application.cadence import WORKER_WORK, note_automation, note_controller, pass_due
from hq.platform.application.claims import refuse_report
from hq.platform.application.connections.rows import (
    ConnectionRecord,
    StepFailure,
    record_connections,
    record_step_failures,
)
from hq.platform.application.contracts import DOTTED_NAME
from hq.platform.application.controller import (
    ControllerReport,
    claim_next_operation,
    controller_registry,
    renew_operation,
    report_operation,
    schedule_automatic_operations,
    take_grant,
    waiting_profiles,
)
from hq.platform.application.glance_refresh import dashboard_refresh_plan, record_dashboard_observations
from hq.platform.application.inbound import apply_events
from hq.platform.application.inbound_events import InboundBatch, last_event_id
from hq.platform.application.infrastructure import Contract, Resource, controller_contract
from hq.platform.application.input_errors import pydantic_refusal
from hq.platform.application.json_schemas import MESSAGE, OPEN_MESSAGE, POINTER, Int64
from hq.platform.application.outbound_work import JobOutcome, run_for_host
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.resource_operations import RoutesInput
from hq.platform.application.run_evidence import RunProgress
from hq.platform.application.sealing import Sealed, sealer
from hq.platform.application.security import CONTROLLER_INTERFACE, Principal, internal_principal
from hq.platform.application.sweep import Inventory, record_sweep
from hq.platform.application.sweep_verdict import SweepVerdict, begin
from hq.platform.core import bindings
from hq.platform.core.lapses import LEASE_SECONDS
from hq_bridge.protocol import MAX_BODY_BYTES
lazy from hq.domains.control_plane.bridge_contract import declared_names

logger = logging.getLogger("severino.bridge")

Parameters = Mapping[str, Any]
Run = Callable[[Parameters, Any], Any]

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


class Claiming(Reporting):
    lease_seconds: LeaseSeconds = Field(LEASE_SECONDS, alias="lease-seconds", description="Lease length in seconds.")
    capability: list[str] = Field([], description="A kind:action the controller can perform.")
    profile: str = Field(
        "",
        max_length=160,
        # Empty is what the controller's client sends when it names none.
        pattern=f"^$|{DOTTED_NAME.pattern}",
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


class OneResource(Query):
    resource: str = Field(description="Managed resource key.")


class Listening(Query):
    source: InboundSource = Field(description="The channel the listener hears on.")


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
        return renew_operation(
            lane.operation(parameters["operation"]),
            controller_id=parameters["controller-id"],
            lease_seconds=parameters["lease-seconds"],
            events=payload.get("events"),
            status=payload.get("status"),
        )

    return run


def _waiting(parameters: Parameters, payload: Any) -> Any:
    # The host asks before it starts any profile's worker, an idle pass
    # included, so the ask is each of its workers arriving.
    del payload
    profiles = tuple(parameters["profile"])
    for profile in profiles:
        note_automation(profile)
    return {"ok": True, "profiles": waiting_profiles(profiles, capabilities=WORKER_WORK)}


def _export(parameters: Parameters, payload: Any) -> Any:
    del payload
    try:
        resource = ManagedResource.objects.get(key=parameters["resource"])
    except ManagedResource.DoesNotExist as exc:
        raise ValueError("Managed resource was not found.") from exc
    return controller_contract(resource)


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
    del parameters
    return apply_events(payload, principal=internal_principal(CONTROLLER))


def _last_event(parameters: Parameters, payload: Any) -> Any:
    del payload
    return {"ok": True, "last_event_id": last_event_id(InboundSource(parameters["source"]))}


def _schedule(parameters: Parameters, payload: Any) -> Any:
    del payload
    return schedule_automatic_operations(parameters["controller-id"])


def _report(lane: Lane) -> Run:
    def run(parameters: Parameters, payload: Any) -> Any:
        return report_operation(
            lane.operation(parameters["operation"]),
            payload,
            controller_id=parameters["controller-id"],
        )

    return run


def _grant(parameters: Parameters, payload: Any) -> Any:
    operation = CONTROLLER_LANE.operation(parameters["operation"])
    return {"ok": True, "refused": take_grant(operation, payload, controller_id=parameters["controller-id"])}


def _report_refused(lane: Lane) -> Callable[[Parameters, str], None]:
    def refused(parameters: Parameters, refusal: str) -> None:
        # An operation of the other lane is not this caller's to end.
        with suppress(ValueError):
            refuse_report(lane.operation(parameters["operation"]), refusal, controller_id=parameters["controller-id"])

    return refused


@OPEN_MESSAGE
class Acknowledgement(TypedDict):
    """Django's answer to a report; the controller reads only ok."""

    ok: bool


@MESSAGE
class AdmittedExtension(TypedDict):
    """One extension's source, from the plugin lock the image carries."""

    plugin: str
    source_repository: str
    """owner/name of the repository the extension is built from."""
    source_commit: str
    """The commit the image runs."""


@MESSAGE
class Waiting(TypedDict):
    """The profiles asked about that have queued work, in the order asked."""

    ok: bool
    profiles: list[str]


@MESSAGE
class PassDue(TypedDict):
    """Whether a controller pass is due, and why; the reason is empty when none is."""

    ok: bool
    due: bool
    reason: str


@MESSAGE
class LastEvent(TypedDict):
    """The last event HQ took of a source's log, which its listener resumes after; 0 for none."""

    ok: bool
    last_event_id: Int64


@OPEN_MESSAGE
class Operation(TypedDict):
    """The operation a worker holds, as HQ's API says one (its OperationItem): a worker reads its id and action."""

    id: str
    action: str


type Verification = ControllerVerification


@MESSAGE
class Pending(TypedDict, total=False):
    """The operation a claim leased, with the contract version and resource it is of. verification is the action's
    declared verification policy, when it has one; input is what claimed work binds to.
    """

    ok: Required[bool]
    operation: Required[Operation | None]
    schema_version: int
    resource: Resource
    verification: Annotated[Verification, POINTER]
    """The operation's action's verification policy, when it declares one."""
    input: Annotated[
        RunInput
        | LoginsInput
        | RoutesInput
        | PublishInput
        | SaveInput
        | ProposeInput
        | WriteInput
        | MergeInput
        | StopInput
        | AccountInput,
        POINTER,
    ]
    """What a claimed run, try of the logins, approval of routes, publish of a route, save of a firewall's path,
    proposal, write of a workflow, merge, stop or person's GitHub account binds to; a claim of any other work carries none.
    """
    renewal: Annotated[CertificateRenewal, POINTER]
    """When the certificate the work is on was last decided to be due; absent before that and for any other."""
    callbacks: Callbacks
    """The callback URLs an apply of HQ's API in Pocket ID keeps on each sign-in proxy's client, by its client id;
    absent before a site signs in through one and for any other work.
    """
    author: Annotated[GitHubAuthor, POINTER]
    """Whose decision a claimed change to git is; absent where nobody's own is, so HQ's App merges it."""
    opted_in: list[str]
    """For a claimed change to git, each repository a project opts in to dependency updates, as owner/name: the ones
    HQ's App may change. Any other work carries none.
    """


class Renewal(BaseModel):
    """A renewed lease. continue false tells the claimant to stop; a held operation's lease is still extended so it can
    report what it did.
    """

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    ok: bool
    continue_: bool = Field(alias="continue")
    reason: Literal["", "Held", "Cancelled"]
    """Why the claimant stops: its asker is held by the pause or a block, or the operation was cancelled. Empty while
    it goes on.
    """
    lease_expires_at: datetime | None


@MESSAGE
class Capability(TypedDict):
    kind: ResourceKind
    action: str


@MESSAGE
class LockedAction(TypedDict):
    """An action the registry refuses, and the reason it gives."""

    kind: ResourceKind
    action: str
    reason: str


@MESSAGE
class ControllerRegistry(TypedDict):
    """What the controller may do and where each kind is read, from HQ's provider declarations."""

    ok: bool
    capabilities: list[Capability]
    """Actions the controller may apply."""
    locked: list[LockedAction]
    connection_providers: dict[str, list[ConnectionProvider]]
    """Each resource kind's connection providers."""
    controller_machine: list[ResourceKind]
    """Kinds that act on the controller's own machine, through hq-host's socket there, with no connection between."""
    enrolled: list[ResourceKind]
    """Kinds that act through a key the controller holds, registered at the provider by hand, with no connection between."""
    observations: dict[str, str]
    """Each reading kind's provider."""
    connection_credentials: list[ConnectionProvider]
    """Providers a connection credential is modeled for."""
    logging_in: list[ResourceKind]
    """Kinds read by logging in to a machine: the only readers the controller lets open a shell."""
    extensions: list[AdmittedExtension]
    """Each extension the running image composes, which delivery follows."""


# ---------------------------------------------------------------- pass lines
# What a controller pass prints, one JSON line, declared with the bridge's
# messages so its Go types are generated with theirs.

type PassMode = Annotated[
    Literal["probe", "apply"],
    Field(
        description="Whether a pass only read its connections (probe) or claimed and executed work (apply).",
        json_schema_extra={"x-enum-varnames": ["PassModeProbe", "PassModeApply"]},
    ),
]


@MESSAGE
class ProbePassOutput(TypedDict):
    """The line a probe pass prints on stdout."""

    ok: bool
    mode: PassMode
    claimed: bool
    connections: list[ConnectionRecord]
    warnings: list[str]


@MESSAGE
class PassPhases(TypedDict):
    """The milliseconds each phase of an apply pass took: the claim before the sweep, the sweep, the schedule, the
    claim after it, and the steps report.
    """

    drain: Int64
    sweep: Int64
    schedule: Int64
    claim: Int64
    steps: Int64


@MESSAGE
class IdlePassOutput(TypedDict):
    """The line an apply pass prints when it found nothing to claim."""

    ok: bool
    mode: PassMode
    claimed: bool
    phases: PassPhases


@MESSAGE
class AppliedOperationOutput(TypedDict):
    """The line an apply pass prints for one operation it ran."""

    ok: bool
    operation: str
    resource: str
    changed: bool


@MESSAGE
class RefusedOperationOutput(TypedDict):
    """The line an apply pass prints for one operation a provider refused."""

    ok: bool
    operation: str
    resource: str
    message: str
    detail: NotRequired[str]
    """The refusal's cause in its own text, kept apart from the message; empty for none."""


# The lines a pass prints, each a root of the contract no path names.
LINES = (ProbePassOutput, IdlePassOutput, AppliedOperationOutput, RefusedOperationOutput)


type BridgeBody = Annotated[
    str,
    Field(
        max_length=MAX_BODY_BYTES,
        description="One bridge message as sent: maxLength is the most bytes either side accepts as a request or an "
        "answer.",
    ),
]


@MESSAGE
class Problem(TypedDict):
    """An RFC 9457 problem: why HQ refused or failed a bridge call."""

    type: NotRequired[str]
    title: str
    status: Annotated[int, Field(ge=400, le=599)]
    detail: str


class Unread(ValueError):
    """A payload that is not its action's body, in words."""


@dataclass(frozen=True, slots=True)
class Action:
    """One thing the controller may ask: its path, what it takes and answers,
    and what a person calls its asking, the title of every audit row written
    while it runs (``audit_words.title_of``). The contract's paths are emitted
    from these (``bridge_registry.paths``).
    """

    name: str
    title: str
    run: Run
    summary: str
    answer: Any
    query: type[Query] = Query
    body: Any = None
    # What HQ does about a call it refuses, for the reason in words.
    gives_up: Callable[[Parameters, str], None] | None = None

    def read(self, payload: Any) -> Any:
        """``payload`` as this action's body, the one value its run receives;
        a ValueError, in words, when it is not one.

        The bridge's one door for secrets: nothing past it holds one. Struck
        rather than refused, since an outsider writes some of these strings,
        and held to the body as struck, so what an action reads conforms.
        """

        payload, strikes = struck(payload, declared_names(), verified_tokens(self.body))
        for pointer, what in strikes:
            logger.warning("bridge.secret_struck action=%s at=%s held=%s", self.name, pointer, what)
        try:
            return _adapter(self.body).validate_json(json.dumps(payload), strict=True)
        except PydanticError as exc:
            raise Unread(pydantic_refusal(f"The {self.name} payload", exc.errors()).message) from exc

    def serve(self, parameters: Parameters, payload: Any) -> Any:
        """What the bridge answers the JSON ``payload`` with ``parameters``,
        read through the door and run under the controller's binding: the one
        path a call takes, a test's (``report_testing.bridged``) included.

        Raises ``Unread`` for a payload that is not this action's body.
        """

        # The bridge's door: whatever an action writes is the controller's.
        with bindings.operation_context(
            interface=CONTROLLER_INTERFACE, actor=CONTROLLER, operation=f"bridge.{self.name}"
        ):
            try:
                answer = self.run(parameters, self.read(payload))
            except ValueError as refusal:
                if self.gives_up is not None:
                    self.gives_up(parameters, worded(self.name, refusal))
                raise
            refused_reports.accepted(self.name, controller_of(parameters))
            return answer

    def refused(self, controller_id: str, status: int, detail: str) -> None:
        """Keep that the bridge refused this action, which ran nothing of it,
        so a controller whose reports stop landing is a finding and not a silence."""

        with bindings.operation_context(
            interface=CONTROLLER_INTERFACE, actor=CONTROLLER, operation=f"bridge.{self.name}.refused"
        ):
            refused_reports.note(self.name, controller_id, status, detail)

    def refusal(self, payload: Any) -> str | None:
        """Why ``payload`` is not this action's, in words; None when it is."""

        try:
            self.read(payload)
        except ValueError as exc:
            return str(exc)
        return None


def worded(name: str, refusal: ValueError) -> str:
    """``refusal`` of the action ``name`` in words. Pydantic's own text repeats
    the input it refused, and its refusal never does."""

    if isinstance(refusal, PydanticError):
        return pydantic_refusal(name, refusal.errors()).message
    return str(refusal)


def controller_of(parameters: Parameters) -> str:
    """The controller a call's ``parameters`` name, or "" for one that names none."""

    named = parameters.get("controller-id")
    return named if isinstance(named, str) else ""


def _queue(lane: Lane) -> tuple[Action, ...]:
    """The three actions that lease queued work and end it, held to ``lane``."""

    return (
        Action(
            "claim",
            "The controller took the next queued work",
            _claim(lane),
            "Lease the next compatible operation.",
            Pending,
            Claiming,
        ),
        Action(
            "renew",
            "A worker said how far it is on queued work",
            _renew(lane),
            "Extend a claimed operation's lease, say whether to go on, and hold what it did so far.",
            Renewal,
            Renewing,
            RunProgress,
        ),
        Action(
            "report",
            "The controller reported how queued work ended",
            _report(lane),
            "Report an operation's result.",
            Acknowledgement,
            Operating,
            ControllerReport,
            gives_up=_report_refused(lane),
        ),
    )


# The controller's socket: the whole contract.
ACTIONS: tuple[Action, ...] = (
    *_queue(CONTROLLER_LANE),
    Action(
        "export",
        "The controller read what a record declares",
        _export,
        "The contract for one resource.",
        Contract,
        OneResource,
    ),
    Action(
        "keep-grant",
        "The controller handed back a person's GitHub grant",
        _grant,
        "Keep a person's GitHub grant in place of the one it was made from.",
        GitHubGrantAnswer,
        Operating,
        GitHubGrantKept,
    ),
    Action(
        "schedule",
        "The controller queued the automatic work",
        _schedule,
        "Queue the operations the contracts call for.",
        Acknowledgement,
        Reporting,
    ),
    Action(
        READINGS_ACTION,
        "The controller read what exists",
        _sweep,
        "Record one sweep.",
        Acknowledgement,
        Reporting,
        Inventory,
    ),
    Action(
        "connections",
        "The controller reported what it can reach",
        _connections,
        "Record the connections this controller carries.",
        Acknowledgement,
        Reporting,
        list[ConnectionRecord],
    ),
    Action(
        "steps",
        "The controller reported the work it could not finish",
        _steps,
        "Record the work one pass could not finish.",
        Acknowledgement,
        Reporting,
        list[StepFailure],
    ),
    Action(
        "analytics",
        "The controller sent site analytics",
        _analytics,
        "Record site analytics.",
        Acknowledgement,
        Reporting,
        AnalyticsReadings,
    ),
    Action(
        "analytics-plan",
        "The controller asked which analytics to read",
        _analytics_plan,
        "The window to read for each site.",
        AnalyticsPlan,
        body=list[AnalyticsSiteIdentity],
    ),
    Action(
        "sweep-due",
        "The controller asked which readings are due",
        _sweep_due,
        "Whether to sweep now, and why.",
        SweepVerdict,
        Reporting,
    ),
    Action(
        "pass-due",
        "The controller's host asked whether a pass is due",
        _pass_due,
        "Say whether a controller pass would find anything to do now, and why.",
        PassDue,
    ),
    Action(
        "glance-plan",
        "The controller asked which panels to refresh",
        _glance_plan,
        "The dashboard panels to refresh.",
        GlancePlan,
        Reporting,
    ),
    Action(
        "glance",
        "The controller refreshed the dashboard",
        _glance,
        "Record dashboard observations.",
        Acknowledgement,
        Reporting,
        GlanceObservations,
    ),
    Action(
        "registry",
        "The controller read what each provider declares",
        _registry,
        "The provider declarations the controller acts on.",
        ControllerRegistry,
    ),
    Action(
        "job",
        "The controller ran scheduled work",
        _job,
        "Do one piece of scheduled work to its end, as a job.",
        JobOutcome,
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
        Waiting,
        Profiles,
    ),
)
# The socket the listener and the Docker watcher tell HQ of events on, and
# nothing else: what either can ask is that HQ read again, and which event it
# took last.
EVENTS_ACTIONS: tuple[Action, ...] = (
    Action(
        "events",
        "The listener said what happened outside",
        _events,
        "Record the events a source reports, and ask for the readings they make due.",
        Acknowledgement,
        body=InboundBatch,
    ),
    Action(
        "last-event",
        "The listener asked which event HQ took last",
        _last_event,
        "Name the last event HQ took of a source's log.",
        LastEvent,
        Listening,
    ),
)
# Every action by name, whichever sockets serve it.
DECLARED = {action.name: action for action in (*ACTIONS, *WORKER_ACTIONS, *EVENTS_ACTIONS)}
