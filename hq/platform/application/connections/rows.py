"""Every connection the controllers reported: recorded as each report says, read
once per projection, and forgotten by the person who removed one on purpose."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from django.db import transaction
from django.db.models import F
from pydantic import Field

from hq.domains.control_plane.bridge_names import FailureClass
from hq.domains.control_plane.connection_kinds import connection_kinds
from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND, HostRenderStatusRecord
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.core.audit import CONNECTION_AUDIT_TYPE, record_event, record_operation
from hq.platform.core.models import AuditLog
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission

from ..checks import Need, require
from ..command_fields import Describe
from ..command_target import Target
from ..contracts import endpoint_has_private_parts
from ..effects import Effect
from ..integration_specs import CapabilitySpec
from ..moments import moment
from ..projection import projected
from ..security import Capability, Principal
lazy from ..entity_links import entity_link
lazy from ..facts import loaded, snapshots_of
lazy from ..inventory import read_at
lazy from ..projection import iso
lazy from ..references import Kind
lazy from ..sweep_verdict import probed


@projected
def connection_rows() -> tuple:
    """Every reported connection row, read once per projection and shared."""

    return tuple(ProviderConnection.objects.all())


def offered_rows() -> tuple:
    """The connections a press or a menu may act through: each one a controller reports now."""

    return tuple(row for row in connection_rows() if row.unreported_at is None)


# ----- Where credentials are kept -----

# The one vault HQ reads, as a page names it.
VAULT = "1Password"


@projected
def from_vault() -> frozenset[str]:
    """Each controller whose machine reads its credentials from 1Password: one
    that reports a connection's item, or whose renderer says it asked
    Connect. Any other's machine keeps its own. One that reports no connection
    at all is judged by those it last did."""

    reporting = {row.controller_id for row in offered_rows()}
    return frozenset(
        (
            *(
                row.controller_id
                for row in connection_rows()
                if row.store and (row.unreported_at is None or row.controller_id not in reporting)
            ),
            *(
                snapshot.controller_id
                for snapshot in snapshots_of(RENDER_STATUS_KIND)
                for record in loaded(snapshot, HostRenderStatusRecord)
                if record.status and record.status.connect
            ),
        )
    )


# ----- What a controller reports -----

# How 1Password names an item, and its vault or field, in a reference.
ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAME = re.compile(r"^[^\x00-\x1f\x7f/]{1,200}$")
BOOTSTRAP = re.compile(r"^op://([^\x00-\x1f\x7f/]{1,200})/([^\x00-\x1f\x7f/]{1,200})$")


def store_references(raw: Any) -> dict[str, str]:
    """The ``vault``, ``item`` and ``bootstrap`` references a controller reported.

    Anything else is dropped, and so is a value that is not a reference: this
    field carries names, never values.
    """

    if not isinstance(raw, Mapping):
        return {}
    vault = str(raw.get("vault") or "").strip()
    item = str(raw.get("item") or "").strip()
    bootstrap = str(raw.get("bootstrap") or "").strip()
    found: dict[str, str] = {}
    if _NAME.match(vault) and ITEM_ID.match(item):
        found.update(vault=vault, item=item)
    match = BOOTSTRAP.match(bootstrap)
    # A bootstrap the controller's own vault holds is one the controller reads.
    # 1Password resolves a vault name without regard to case.
    if match and match.group(1).strip().casefold() != vault.casefold():
        found["bootstrap"] = bootstrap
    return found


@MESSAGE
class ConnectionRecord(TypedDict):
    """One connection the controller carries and what its probe found."""

    connection_ref: str
    provider: str
    endpoint: str
    manages: bool
    probed: bool
    ok: bool
    detail: str
    """What the probe found, or HQ's words for why it failed."""
    cause: NotRequired[str]
    """A failed probe's cause in its own text, kept apart from the detail; empty for none."""
    reaches: list[str]
    failure: NotRequired[FailureClass]
    carried: NotRequired[bool]
    expires_at: NotRequired[str]
    """Credential expiry the probe read, when it read one."""
    store: NotRequired[Annotated[Any, Field(json_schema_extra={"x-go-type": "any"})]]
    """Where the connection's credentials are stored, as connection_env reports it."""


@MESSAGE
class StepFailure(TypedDict):
    """Work one pass could not finish; subject is the connection ref it used."""

    step: str
    subject: str
    reason: str


@transaction.atomic
def record_step_failures(payload: list[dict[str, Any]], *, admitted: Admitted) -> dict[str, Any]:
    """Store the work one pass could not finish, against the connection it used.

    Reported at the end of a pass and written onto the rows the sweep wrote at
    the start of it, so a failure that happened after the sweep still lands on
    the right connection.
    """

    controller_id = admission(admitted).controller_id
    by_ref: dict[str, list[dict[str, str]]] = {}
    for item in payload:
        subject = item["subject"].strip()
        step = item["step"].strip()
        # A failure naming no connection or no step has no row to stand on.
        if not subject or not step:
            continue
        by_ref.setdefault(subject, []).append({"step": step[:200], "reason": item["reason"][:120]})
    updated = 0
    # Every connection this controller carries is written, those with nothing
    # to report included: a pass that cleared a failure has to be able to say
    # so, or the last one would stand forever.
    for connection in ProviderConnection.objects.filter(controller_id=controller_id):
        failing = by_ref.get(connection.connection_ref, [])
        if connection.failing_steps == failing:
            continue
        connection.failing_steps = failing
        connection.save(update_fields=["failing_steps"])
        updated += 1
    return {"ok": True, "updated": updated}


@transaction.atomic
def record_connections(payload: list[dict[str, Any]], *, admitted: Admitted) -> dict[str, Any]:
    """Store what one controller can currently reach.

    Scoped to the controller that reported it. A connection it reported before
    and leaves out now is kept and marked (``ProviderConnection.unreported_at``):
    offered nowhere, and still a tool this install has, until a person forgets
    it (``forget_connection``). A connection of a provider HQ declares none of
    is for nothing HQ does, so it is not kept.
    """

    controller_id = admission(admitted).controller_id
    observed_at = read_at(controller_id)
    stored = []
    for connection in payload:
        connection_ref = connection["connection_ref"].strip()
        if not connection_ref or connection["provider"] not in connection_kinds():
            continue
        endpoint = connection["endpoint"][:500]
        if endpoint and endpoint_has_private_parts(endpoint):
            raise ValueError(f"Connection {connection_ref!r} endpoint contains private URL parts.")
        if connection.get("carried"):
            # Reported without being asked again, because HQ said its last
            # answer was recent and good. The probe's result and time are kept,
            # so the page says when it was last really checked; the report is
            # this pass's. A connection HQ has never seen answer cannot be
            # carried.
            carried = ProviderConnection.objects.filter(
                controller_id=controller_id, connection_ref=connection_ref
            ).update(
                provider=connection["provider"],
                endpoint=endpoint,
                manages=connection["manages"],
                store=store_references(connection.get("store")),
                reported_at=observed_at,
                unreported_at=None,
            )
            if carried:
                stored.append(connection_ref)
                continue
        before = (
            ProviderConnection.objects.filter(controller_id=controller_id, connection_ref=connection_ref)
            .values_list("reachable", "probed", "manages")
            .first()
        )
        row, _ = ProviderConnection.objects.update_or_create(
            controller_id=controller_id,
            connection_ref=connection_ref,
            defaults={
                "provider": connection["provider"],
                "endpoint": endpoint,
                "reaches": [name for name in connection["reaches"] if name],
                "reachable": connection["ok"],
                "probed": connection["probed"],
                "detail": connection["detail"][:500],
                "cause": connection.get("cause", "")[:500],
                # Why a probe failed is kept only for one that did.
                "failure": "" if connection["ok"] else connection.get("failure", ""),
                "manages": connection["manages"],
                "expires_at": moment(connection.get("expires_at"), naive="refuse"),
                "store": store_references(connection.get("store")),
                "observed_at": observed_at,
                "reported_at": observed_at,
                "unreported_at": None,
            },
        )
        # The row carries when it was last checked; the audit log carries changes.
        if before is None or before[:2] != (row.reachable, row.probed):
            _record_probe(row)
        if (before[2] if before else False) != row.manages:
            _record_manages(row)
        stored.append(connection_ref)
    # Dated by the first report that leaves it out: later ones leave it alone.
    left_out = ProviderConnection.objects.filter(controller_id=controller_id, unreported_at=None)
    left_out.exclude(connection_ref__in=stored).update(
        unreported_at=observed_at, reachable=False, failure="", detail="Not in HQ's last read.", cause=""
    )
    probed(payload, observed_at)
    return {
        "ok": True,
        "recorded": sorted(stored),
        "observed_at": iso(observed_at),
    }


def _record_probe(row: ProviderConnection) -> None:
    """A routine event for a connection first seen, or whose probe outcome changed."""

    if not row.probed:
        outcome = "not probed"
    elif row.reachable:
        outcome = "reachable"
    else:
        outcome = "unreachable"
    record_event(
        action=AuditLog.Action.OBSERVED,
        obj=row,
        type_label=CONNECTION_AUDIT_TYPE,
        message=f"Probed, {outcome}",
        metadata={"controller_id": row.controller_id, "provider": row.provider},
        connection=row.connection_ref,
        name=entity_link(Kind.CONNECTION, row.connection_ref).label,
    )


def _record_manages(row: ProviderConnection) -> None:
    """Whether a connection may make records managed. Kept, never pruned."""

    record_event(
        action=AuditLog.Action.SETTINGS_CHANGED,
        obj=row,
        type_label=CONNECTION_AUDIT_TYPE,
        message="Allowed to manage its records" if row.manages else "Set to observe only",
        metadata={"controller_id": row.controller_id, "provider": row.provider},
        connection=row.connection_ref,
        name=entity_link(Kind.CONNECTION, row.connection_ref).label,
    )


# ----- Forgetting one -----

FORGET = "infrastructure.connection.remove"


@dataclass(frozen=True, slots=True)
class ConnectionForgetCommand:
    """Forgetting one connection names nothing but the connection."""


class ConnectionForgotten(TypedDict):
    """The connection HQ no longer holds."""

    ok: Literal[True]
    connection: Annotated[str, Describe("The connection HQ stopped tracking, by its name.")]


def _held(ref: str | int) -> ProviderConnection | None:
    """The connection of this name, one no controller reports before one that is."""

    found = ProviderConnection.objects.filter(connection_ref=ref)
    return found.order_by(F("unreported_at").desc(nulls_last=True)).first()


def _unreported() -> list[str]:
    return list(ProviderConnection.objects.filter(unreported_at__isnull=False).values_list("connection_ref", flat=True))


CONNECTION = Target(
    noun="connection", find=_held, named_by="name", names=_unreported, reads=Capability.MANAGE_INFRASTRUCTURE
)
UNREPORTED = Need(
    "connection-gone",
    lambda connection: connection.unreported_at is not None,
    "A controller still reports this connection. Remove it where its credential is kept, then stop tracking it once HQ no longer reads it",
)


def forget_connection(
    _command: ConnectionForgetCommand, *, principal: Principal, current: ProviderConnection
) -> ConnectionForgotten:
    """Remove what HQ keeps of a connection no controller reports. A report that carries it again brings it back."""

    del principal
    ref = current.connection_ref
    with transaction.atomic():
        row = ProviderConnection.objects.select_for_update().get(pk=current.pk)
        require((UNREPORTED,), row)
        # No signal writes a connection's rows, which the controller's reports keep.
        record_operation(
            CONNECTION_AUDIT_TYPE,
            "Stopped tracking",
            action=AuditLog.Action.DELETED,
            obj=row,
            metadata={"controller_id": row.controller_id, "provider": row.provider},
            connection=ref,
            name=entity_link(Kind.CONNECTION, ref).label,
        )
        row.delete()
    return {"ok": True, "connection": ref}


def forget_capability() -> CapabilitySpec:
    return CapabilitySpec(
        FORGET,
        "Stop tracking a connection no controller reports, once it was removed on purpose.",
        Effect.REMOTE_WRITE,
        Capability.MANAGE_INFRASTRUCTURE,
        ConnectionForgetCommand,
        forget_connection,
        CONNECTION,
        needs=(UNREPORTED,),
        execution_notes=(
            "Remove what HQ keeps of the connection; what was read through it ages out with its reading.",
            "Change nothing where its credential is kept or at the service. A controller that reports it again brings it back.",
        ),
        label="Stop tracking a connection",
        verb="Stop tracking",
        reached_from="control_plane:connections",
    )
