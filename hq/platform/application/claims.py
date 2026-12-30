"""The order queued work is claimed in, and how a claim no report ended is let
go: its lease ran out, its worker went on without it, or HQ refused what its
worker reported. That one piece of work ends or waits again behind the work no
worker has tried, and the rest goes on."""

from datetime import datetime
from typing import Any, Final, NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import OuterRef, Q
from django.utils.text import Truncator

from hq.domains.control_plane.models import OPERATION_LAPSE, OperationRequest
from hq.platform.core.attribution import own_operation

from .labels import prose
from .resource_operations import RELEASED, call_off, drop_leases, end, switched_off
from .run_evidence import RUN_EVENTS, STOPPED_REPORTING, run_events
from .run_outcome import OUTCOME, Ending, ended_as
from .ui import ended
lazy from .automation_runs import other_profiles
lazy from .cadence import AUTOMATION_WORK, ask
lazy from .entity_links import record_name
lazy from .hq_self import is_own

# Untried work first, then by when it was asked: work that stopped its worker
# never stands before work that has yet to have a turn.
QUEUE_ORDER: Final = ("attempt_count", "created_at", "pk")
# How many claims of one piece of work may stop reporting before it ends as failed.
TRIES: Final = 3
# The most a run's ending may say (``RunOutcome``).
_SAID: Final = 500


def before_it() -> Q:
    """The queued work a claim takes before the outer query's, by ``QUEUE_ORDER``."""

    before, level = Q(), Q()
    for field in QUEUE_ORDER:
        before |= level & Q(**{f"{field}__lt": OuterRef(field)})
        level &= Q(**{field: OuterRef(field)})
    return before


class Claiming(NamedTuple):
    """A playbook worker's claim: whose, of which profile's work, and by which name (``claim_attempt``)."""

    controller_id: str
    profile: str
    attempt: str

    @property
    def left(self) -> Q:
        """The work this worker claimed by another name. It does one thing at a
        time and keeps a claim's name until that work has ended or is given up
        (``hq_runner.journal``), so it holds none of it any more."""

        named = Q(state=OperationRequest.State.CLAIMED, claimed_by=self.controller_id, action__in=AUTOMATION_WORK)
        return named & ~Q(claim_attempt__in=("", self.attempt)) & ~other_profiles(self.profile)


def stopped(operation: OperationRequest, result: dict[str, Any], message: str = "", *, lapsed: bool = False) -> None:
    """End a run whose lease ``lapsed``, whose worker stopped before it
    reported, or whose report HQ refused, which ``message`` says, as one whose
    outcome is unknown, whatever the worker said."""

    said = {**result, OUTCOME: ended_as(Ending.UNKNOWN, message=message)}
    end(operation, OperationRequest.State.CANCELLED, said, lapsed=lapsed)


def _unheard(operation: OperationRequest, message: str = "", reason: str = "", *, lapsed: bool = False) -> None:
    """End work whose report HQ does not have, saying ``message``: a run, which
    may have changed its machines, ``stopped``, and anything else failed, with
    ``reason``; a merge or a save may have changed git."""

    if operation.action == OperationRequest.Action.RUN:
        stopped(operation, {RUN_EVENTS: list(run_events(operation))}, message, lapsed=lapsed)
        return
    if operation.action in (OperationRequest.Action.MERGE, OperationRequest.Action.SAVE):
        message = prose(ended(message), "The change may be in git.")
    failed = {"ok": False, "message": message, "reason": reason}
    end(operation, OperationRequest.State.FAILED, failed, lapsed=lapsed)


# A second one would undo what a person did since the first.
_ACTS_ONCE: Final = {OperationRequest.Action.STOP: "stopped", OperationRequest.Action.RESTART: "restarted"}


def own_ending(operation: OperationRequest) -> str:
    """How a stop or a restart of HQ's own container ended, which HQ having
    started since it was claimed tells; "" for any other work."""

    did, claimed_at = _ACTS_ONCE.get(OperationRequest.Action(operation.action)), operation.claimed_at
    if did is None or operation.resource is None or claimed_at is None or claimed_at >= settings.BOOTED_AT:
        return ""
    spec = operation.resource.spec
    if not is_own(spec.get("host", ""), spec.get("name", "")):
        return ""
    return "HQ stopped, then started again." if operation.action == OperationRequest.Action.STOP else "HQ restarted."


def _repeats(work: OperationRequest) -> bool:
    if work.action == OperationRequest.Action.RUN:
        return work.resource is not None and work.resource.spec.get("retry") == "safe"
    return work.action not in _ACTS_ONCE


def _untold(operation: OperationRequest) -> None:
    """End lapsed work that never repeats as one HQ can't tell the outcome of,
    but a stop or a restart of HQ's own container, which HQ started again since."""

    did = _ACTS_ONCE.get(OperationRequest.Action(operation.action))
    if did is None or operation.resource is None:
        _unheard(operation, lapsed=True)
        return
    if own := own_ending(operation):
        end(operation, OperationRequest.State.SUCCEEDED, {"message": own, "changed": True}, lapsed=True)
        return
    name = record_name(operation.resource.kind, operation.resource.spec, operation.resource.key)
    stopped(operation, {}, f"HQ can't tell whether {name} {did}", lapsed=True)


def release_lapsed(now: datetime, *, claiming: Claiming | None = None) -> None:
    """Put back the work whose lease ran out, or end it.

    Asked before every claim, so work nobody is doing never holds a playbook or
    a machine. What the worker ``claiming`` left behind is let go with it,
    however long its lease had yet to run. A run its manifest does not call
    safe to repeat, a stop and a restart (``_repeats``) may have acted before
    their worker stopped, so again could act twice: each ends as one whose
    outcome is unknown (``_untold``), and a playbook's page says what its retry
    (``AdoptedProcedure.retry``) lets it do next (``RETRY_WORDS``). Work for a
    switched-off record is called off, and work claimed ``TRIES`` times ends
    (``_unheard``). Each ending is saved under its own id.
    """

    waits: list[OperationRequest] = []
    unheld = OPERATION_LAPSE.q(now) if claiming is None else OPERATION_LAPSE.q(now) | claiming.left
    for operation in OperationRequest.objects.select_for_update().select_related("resource").filter(unheld):
        run = operation.action == OperationRequest.Action.RUN
        with own_operation(operation):
            if not _repeats(operation):
                _untold(operation)
            elif switched_off(operation):
                call_off(operation)
            elif operation.attempt_count >= TRIES:
                said = f"{STOPPED_REPORTING} on attempt {operation.attempt_count}"
                _unheard(operation, said, "Lapsed", lapsed=True)
            else:
                waits.append(operation)
                if run:
                    ask(doorbell="automation")
    if waits:
        OperationRequest.objects.filter(pk__in=[each.pk for each in waits]).update(
            state=OperationRequest.State.QUEUED, **RELEASED
        )
        drop_leases(*(each.lease_id for each in waits))


@transaction.atomic
def refuse_report(operation_id: str, refusal: str, *, controller_id: str) -> None:
    """End the work ``controller_id`` holds whose report HQ refused, with why.

    The same report is refused however often it is sent, so waiting for its
    lease to run out would only have the work done again to the same end. A
    worker told so clears its journal (``hq_runner.worker``), so no report is
    to come and the claim's name is let go. Work it does not hold is left as it stands.
    """

    held = OperationRequest.objects.select_for_update().select_related("resource")
    operation = held.filter(pk=operation_id, state=OperationRequest.State.CLAIMED, claimed_by=controller_id).first()
    if operation is not None:
        said = Truncator(f"HQ refused its report: {refusal}").chars(_SAID)
        with own_operation(operation):
            _unheard(operation, said, "ReportRefused")
