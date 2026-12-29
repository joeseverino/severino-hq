"""Who asked for a held request or a queued operation, which both keep alike:
the one place that writes who asked, tells whether a caller did, and says who
a row runs as. An agent reads, cancels and is told of its own rows alone."""

from typing import TYPE_CHECKING

from .command_target import stored
from .security import Principal

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

    from .security import Capability


def asked_as(principal: Principal) -> dict[str, str]:
    """What every row ``principal`` itself asked for holds, and no other caller's does, as a filter takes it."""

    return {
        "requested_actor": principal.actor,
        "requested_interface": principal.interface,
        "requested_person_key": principal.person_key,
    }


def kept(principal: Principal) -> dict[str, str]:
    """Who asked, as a row ``principal`` asks for keeps it: with the device it
    called from, which a block on that device reads (``agent_access.held_askers``)."""

    return {**asked_as(principal), "requested_device": principal.device}


def asked_it(row: ApprovalRequest | OperationRequest, principal: Principal) -> bool:
    """Whether ``principal`` itself asked for ``row``."""

    return all(getattr(row, name) == value for name, value in asked_as(principal).items())


def own[Row: (ApprovalRequest, OperationRequest)](model: type[Row], row_id: str, *, principal: Principal) -> Row | None:
    """The row of ``model`` that ``principal`` itself asked for, by its id: None
    as much for another caller's as for an id nothing holds, so a caller
    learns nothing of a row that is not its own."""

    return stored(model, **asked_as(principal))(row_id)


def runs_as(
    row: ApprovalRequest | OperationRequest,
    capabilities: frozenset[Capability | str] = frozenset(),
    *,
    approved_by: str = "",
    approval: str = "",
    passkey_at: float | None = None,
) -> Principal:
    """Who ``row`` runs as: its asker, with the approver, the approval given and the approver's passkey for it."""

    return Principal(
        row.requested_actor,
        row.requested_interface,
        capabilities,
        approved_by=approved_by,
        approval=approval,
        person_key=row.requested_person_key,
        device=row.requested_device,
        passkey_at=passkey_at,
    )
