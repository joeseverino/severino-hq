"""What a call held for a person answers, typed once for every door that
publishes it, and which held requests a principal reads, decided once for
every reader of one: the ``approvals`` resource and its tasks, the queue each
door reads, and each workflow, which is handed a hold by ``held_in`` alone
(``SequenceSpec.now``), so an instance says no more of a request than the
request's own read does."""

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict

from django.core.exceptions import ValidationError
from django.db.models import Q

from hq.domains.control_plane.models import APPROVAL_LAPSE, ApprovalRequest
from hq.domains.control_plane.reading_parts import refused_parts
from hq.platform.application.routes import reverse

from .answer_fields import CallMessage
from .command_fields import Describe
from .derivations import as_of
from .describe import listed
from .facts import every_snapshot
from .freshness import freshness, stale_after
from .projection import projected, projection_scope
from .records.saves import row
from .security import INTERNAL_INTERFACE, OPERATOR_INTERFACES, Principal
from .site import site_url
lazy from . import sequences
lazy from .pages import reads_page
lazy from .projection import iso

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory

    from .sequences import Holds

# The resource a held request is read by, which a held answer names for a
# caller whose client cannot wait on it as a task.
HELD = "approvals"
# The page a held request is read and decided on.
HOLD_PAGE = "approvals:request"


class HeldRequest(TypedDict):
    """A call held for approval: what it asks, who asked, and where it is decided."""

    id: Annotated[
        str, Describe(f"The request's id, which the asking agent reports back to its user and `{HELD}` reads it by.")
    ]
    capability: Annotated[str, Describe("The command it would run, by name.")]
    target: Annotated[str, Describe("The record the command would act on, as the call named it; empty for none.")]
    resource_kind: Annotated[
        str, Describe("The type of what it would change, which is why it needs approval; empty for none.")
    ]
    resource_key: Annotated[str, Describe("The key of what it would change; empty for none.")]
    state: Annotated[
        str,
        Describe(
            f"Where the request stands: {listed(ApprovalRequest.State.values)}; "
            f"only a `{ApprovalRequest.State.PENDING}` one can still be decided."
        ),
    ]
    requested_actor: Annotated[str, Describe("Who asked, by the name HQ knows the caller by.")]
    requested_interface: Annotated[str, Describe("How it was asked, such as `api` or `mcp`.")]
    reason: Annotated[str, Describe("Why the caller asked, in its own words; empty when it gave none.")]
    requested_at: Annotated[str, Describe("When it was asked, an ISO 8601 date-time.")]
    expires_at: Annotated[str, Describe("When the request lapses undecided, and nothing is written.")]
    content_fingerprint: Annotated[
        str,
        Describe(
            "A digest of the command and of the state it was checked against. The approval holds only while both "
            "are unchanged."
        ),
    ]
    review_url: Annotated[str, Describe("The absolute address in HQ's web interface where an operator decides it.")]


class AwaitingApproval(TypedDict):
    """A call held for approval, which is no error: nothing is written or queued until an operator approves."""

    status: Annotated[Literal["awaiting_approval"], Describe("That the call waits for approval.")]
    queued: Annotated[Literal[False], Describe("Always false: no work is queued while the call waits.")]
    applied: Annotated[Literal[False], Describe("Always false: nothing changes while the call waits.")]
    message: Annotated[str, Describe("HQ's sentence for the caller: that the change waits, and what to do next.")]
    repeated: Annotated[bool, Describe("Whether this call matched a request already held.")]
    approval: HeldRequest


class HeldCall(AwaitingApproval):
    """A held call as the capability runner answers it: ``ok``, since nothing failed."""

    ok: Literal[True]


class ApprovalApplied(TypedDict):
    """A held change an operator approved, and what it answered when it ran."""

    ok: Literal[True]
    approved: Annotated[str, Describe("The id of the request approved.")]
    result: Annotated[dict[str, Any], Describe("The held call's result once it ran, in its command's own schema.")]
    message: CallMessage


class ApprovalRejected(TypedDict):
    """A held change an operator rejected, so nothing it asked was done."""

    ok: Literal[True]
    rejected: Annotated[str, Describe("The id of the request rejected.")]
    message: CallMessage


class ApprovalWithdrawn(TypedDict):
    """A held change its asker took back, so nothing it asked was done."""

    ok: Literal[True]
    withdrawn: Annotated[str, Describe("The id of the request withdrawn.")]


def serialize_approval(held: ApprovalRequest) -> HeldRequest:
    return row(
        held,
        HeldRequest,
        id=str(held.id),
        requested_at=iso(held.created_at),
        review_url=site_url(reverse("approvals:request", kwargs={"approval_id": held.id})),
    )


def is_no_credential(principal: Principal) -> bool:
    """Whether ``principal`` is a person at a door of their own, or HQ itself:
    any other caller is a credential, which acts on and reads only what it
    asked for. An allowlist, so an interface added later is one."""

    return principal.interface in OPERATOR_INTERFACES or principal.interface == INTERNAL_INTERFACE


def reads_every_hold(principal: Principal) -> bool:
    """Whether ``principal`` reads every held request, rather than only its own.

    A person who may open a held request's page reads them, and HQ composes
    the person's queue, so both read them all. Another caller's requests, and
    who made them, are not a credential's business.
    """

    return is_no_credential(principal) and reads_page(principal, HOLD_PAGE)


def _asker(principal: Principal) -> dict[str, str]:
    """Who asked, as a held request keeps ``principal``."""

    return {
        "requested_actor": principal.actor,
        "requested_interface": principal.interface,
        "requested_person_key": principal.person_key,
    }


def asked_it(held: ApprovalRequest, principal: Principal) -> bool:
    """Whether ``principal`` itself asked for ``held``."""

    return all(getattr(held, name) == value for name, value in _asker(principal).items())


def asked_as(principal: Principal) -> Q:
    """The held requests ``principal`` itself asked for."""

    return Q(**_asker(principal))


def own_held_request(approval_id: str, *, principal: Principal) -> ApprovalRequest | None:
    """The held request ``principal`` itself asked for, by its id, or None.

    None as much for another caller's request as for an id nothing holds, so
    a caller learns nothing of a request that is not its own.
    """

    try:
        return ApprovalRequest.objects.filter(asked_as(principal), pk=approval_id).first()
    except ValueError, ValidationError:
        return None


def pending(*, principal: Principal, limit: int | None = 50, capability: str = "") -> tuple[ApprovalRequest, ...]:
    """Every request still waiting for a person that ``principal`` may read,
    oldest first: only those of ``capability``, when one is named."""

    asker = {} if reads_every_hold(principal) else _asker(principal)
    found = [
        held
        for held in all_waiting()
        if capability in ("", held.capability) and all(getattr(held, name) == value for name, value in asker.items())
    ]
    return tuple(found[:limit])


@projected
def all_waiting() -> tuple[ApprovalRequest, ...]:
    """Every request still waiting for a person, whoever asked, read once per projection.

    A read: one past its expiry is left out whether or not the sweep has
    marked it lapsed (``approvals.lapse_expired``), so it is never offered for
    a decision ``approve`` would refuse.
    """

    waiting = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING)
    # The answer changes as the first of them expires.
    live = waiting.exclude(APPROVAL_LAPSE.q(as_of(APPROVAL_LAPSE, waiting))).order_by("created_at")
    # One whose workflow instance ended is stale, settled so by the sweep that lapses requests.
    with projection_scope():
        return tuple(held for held in live.select_related("instance") if not ended_under(held))


def awaiting_ids(principal: Principal) -> tuple[str, ...]:
    """pending(), as audit object ids."""

    return tuple(str(held.pk) for held in pending(principal=principal, limit=None))


def ended_under(held: ApprovalRequest) -> bool:
    """Whether the workflow instance ``held`` was asked in, as the press of a
    step of it, has ended with its subject, or no longer needs what it asks
    (``SequenceSpec.needs``), so nothing waits on it: it is stale, left out
    wherever requests are listed, judged moved by its Approve and its
    approval, and settled so by ``approvals.lapse_expired``. That is final,
    so only what was read says it: while a reading that was good as it was
    asked is late or refused, a subject that is missing may only be unread."""

    row = held.instance
    spec = sequences.named(row.workflow) if row is not None else None
    if row is None or spec is None or not spec.presses(held.capability) or spec.awaits(row, held):
        return False
    return not unread_since(held.created_at, f"{row.key} {held.resource_key} {held.payload}")


def unread_since(since: datetime, names: str) -> bool:
    """Whether a reading that was good at ``since`` is late or unreachable
    now, or failed for the moment on a part that names something ``names``
    does, so what it does not say may only be unread: one already lost by
    then hid nothing its asker saw."""

    return any(_unread(snapshot, since, names) for snapshot in every_snapshot())


def _unread(snapshot: ProviderInventory, since: datetime, names: str) -> bool:
    read = snapshot.observed_at
    if read is None or read + stale_after(snapshot.kind) <= since:
        return False
    if not (snapshot.connected and snapshot.reachable) or freshness(snapshot.kind, read).stale:
        return True
    return any(part.scope in names for part in refused_parts(snapshot) if part.passing)


@projected
def held_in(reader: Principal) -> Mapping[str, tuple[ApprovalRequest, ...]]:
    """The held requests waiting for a person that ``reader`` may read, oldest
    first, under the workflow instance each was asked in, by its name; one
    in none under the name of its own (``sequences.own_flow``), so none waits unseen."""

    found: dict[str, list[ApprovalRequest]] = {}
    for held in pending(principal=reader, limit=None):
        if (within := held.instance or sequences.own_flow(held)) is not None:
            found.setdefault(within.name, []).append(held)
    return {name: tuple(each) for name, each in found.items()}


def holds_of(workflow: str, reader: Principal) -> Holds:
    """The first of the held requests ``reader`` may read in each instance of
    ``workflow``, by the instance's key."""

    return {
        name.removeprefix(f"{workflow}:"): held
        for name, (held, *_later) in held_in(reader).items()
        if name.startswith(f"{workflow}:")
    }
