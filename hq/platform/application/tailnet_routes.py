"""Approving the routes a tailnet device offers: exactly the set a person was
shown, or their request's card shows, never what the device offers by the time
the controller runs it.

The set is the command's own field from the press to the worker's claim. A
route offered since waits for an approval of its own, and one withdrawn since
is refused by name, here and again by the controller.
"""

from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest

from .approval_subjects import Change
from .command_fields import Describe, RequiredText, stored_in
from .record_errors import PolicyError, StaleRecord
from .resource_operations import ACTION_CAPABILITY, OperationAsked, OperationCommand, RoutesInput, request_lifecycle
from .tailnet import devices, route_words
lazy from .approvals import baseline_of
lazy from .capabilities import Consented

APPROVE_ROUTES: str = ACTION_CAPABILITY[OperationRequest.Action.APPROVE_ROUTES]


@stored_in(OperationRequest)
@dataclass(frozen=True, slots=True)
class ApproveRoutesCommand(OperationCommand):
    """The routes to approve, of those the device offers."""

    routes: Annotated[
        tuple[Annotated[RequiredText, Field(max_length=64)], ...],
        Describe(
            "Empty approves each route the device offers now.",
            api="Name each as the device's `unapproved_routes` does. Any it no longer offers, `details.gone`, refuse the call.",
        ),
    ] = ()


def _asked(command: ApproveRoutesCommand | None, declared: ManagedResource) -> list[str]:
    """The routes a call approves: those it names that still wait, or each
    that waits where it names none. One at a time is under way for a device,
    and answers only an ask for routes it approves."""

    device = devices().get(str(declared.spec.get("node_id", "")))
    offered = (device.advertised_routes or ()) if device is not None else ()
    waiting = device.unapproved_routes if device is not None else ()
    named = command.routes if command is not None else ()
    if gone := sorted({*named} - {*offered}):
        raise StaleRecord("The device no longer offers a route this names. Look again.", details={"gone": gone})
    asked = sorted({*waiting} & {*named} if named else waiting)
    if command is not None:
        verb = OperationRequest.Action.APPROVE_ROUTES
        under_way = declared.operations.filter(action=verb, state__in=UNENDED).first()
        if under_way is not None and not {*asked} <= {*under_way.input.get("routes", ())}:
            raise PolicyError("HQ is approving other routes of this device. Approve these once it ends.", settles=True)
    return asked


def approving(command: ApproveRoutesCommand | None, current: ManagedResource) -> Change:
    """What an approval is of: each route it approves, so a held request that
    names none is stale once another waits or one is withdrawn."""

    routes = _asked(command, current)
    return Change(
        kind=current.kind,
        key=current.key,
        before={},
        after={"routes": [route_words(route) for route in routes]} if routes else {},
        label="Would approve",
        read=baseline_of(current),
    )


def approve_routes(command: ApproveRoutesCommand, *, consented: Consented, current: ManagedResource) -> OperationAsked:
    """Queue the approval of the routes asked for, which the controller is handed by name."""

    return request_lifecycle(
        command,
        consented=consented,
        current=current,
        action=OperationRequest.Action.APPROVE_ROUTES,
        carries={**RoutesInput(routes=_asked(command, current))},
    )
