"""What a record HQ manages must hold for HQ to write it or to act on it.

Each is one ``Check`` over a record or a declaration about to be written
(``Declaration``): a command names those its record must meet
(``CapabilitySpec.needs``), a change is held to those of each declaration it
writes (``declaring``), and the queue asks a verb's again of every operation
it takes (``acting``), so no place says one its own way.
"""

from collections.abc import Mapping
from dataclasses import replace
from functools import cache
from typing import Any, Final

from django.conf import settings

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.providers import (
    PROVIDERS,
    controller_action_policy,
    enabled_controller_actions,
    spec_withheld,
)

from .adoption import manages_through, observes_only, write_gap
from .approval_subjects import Declaration
from .checks import Need, Reading
from .derived_inputs import removals_pending
from .projection import read_once
lazy from .connections.rows import offered_rows
lazy from .infrastructure import AUTHORED_KINDS
lazy from .resource_operations import supervision

LIFECYCLE_VERBS: Final = frozenset({"start", "stop", "restart", "reset-failed", "enable"})


def _manages():
    return read_once("record_needs.manages", manages_through)


def writable(kind: str, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """``spec`` through a connection that lets HQ change it, where its kind
    names its connection and one does; else ``spec``, which none can write."""

    provider = PROVIDERS[kind]
    if "connection_ref" not in provider.spec_type.model_fields or not observes_only(kind, spec, _manages()):
        return spec
    through = [row for row in offered_rows() if row.manages and row.provider in provider.connection_providers]
    return {**spec, "connection_ref": through[0].connection_ref} if through else spec


def _connection(record) -> Reading:
    gap = write_gap(record.kind, record.spec, _manages())
    return Reading.met() if gap is None else Reading.unmet(detail=gap.refusal, fix_url=gap.setup_url)


def _seen_by_the_public(record) -> bool:
    """Whether HQ writing or applying it could change what the public internet
    sees: a domain's declaration has no reconcile, so it never does."""

    return PROVIDERS[record.kind].public_effect and any(kind == record.kind for kind, _ in enabled_controller_actions())


def _reachable(record) -> bool:
    found = supervision(record)
    return found is None or found.reachable


def _as_its_source_wrote(each: Declaration) -> bool:
    was = each.was
    return was is not None and (each.kind, each.key, each.spec) == (was.kind, was.key, was.spec)


WRITABLE = Need("connection-writes", _connection, "The connection for this change only lets HQ read")
PUBLIC_DNS = Need(
    "public-dns",
    lambda _record: settings.SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS,
    "Public DNS changes are off on this server",
    applies=_seen_by_the_public,
)
SWITCHED_ON = Need("switched-on", lambda record: record.enabled, "It is switched off in HQ")


def _stays(record: ManagedResource | Declaration) -> Reading:
    return Reading.unmet(settles=True) if record.key in removals_pending() else Reading.met()


STAYS = Need(
    "stays",
    _stays,
    "A removal is in progress",
)
# The controller asks a unit only through root's socket on its own machine.
UNIT_IN_REACH = Need(
    "unit-in-reach", _reachable, "A systemd unit runs this container, and HQ asks a unit only on the machine HQ runs on"
)
EDITED_HERE = Need(
    "edited-here", lambda record: not spec_withheld(record.kind), "This record is changed from its own page, not here"
)
# A record only its source writes keeps what that source wrote.
OF_ITS_SOURCE = Need(
    "of-its-source",
    _as_its_source_wrote,
    "HQ writes this record from its source. Here it is only switched off or on",
    applies=lambda each: not {each.kind, each.was.kind if each.was else each.kind} <= {*AUTHORED_KINDS},
)


@cache
def acting(verb: str) -> tuple[Need, ...]:
    """What a record must meet for HQ to be asked for ``verb`` of it.
    Whether its state allows a lifecycle verb is the last sweep's guess, which
    the controller judges as it runs, so only the record is judged."""

    def runs(record) -> Reading:
        allowed, why = controller_action_policy(record.kind, verb)
        return Reading.met() if allowed else Reading.unmet(detail=why)

    taken = Need("takes-verb", runs, "HQ does not do that to this type of record")
    if verb == OperationRequest.Action.DELETE:
        # A paused record can still be removed.
        return (taken, WRITABLE)
    return (
        taken,
        STAYS,
        SWITCHED_ON,
        WRITABLE,
        *((PUBLIC_DNS,) if verb == OperationRequest.Action.RECONCILE else ()),
        *((UNIT_IN_REACH,) if verb in LIFECYCLE_VERBS else ()),
    )


def forgotten(record) -> bool:
    """Whether removing ``record`` only stops HQ tracking it: HQ deletes at a
    provider only through a connection that manages."""

    return PROVIDERS[record.kind].declaration_only or observes_only(record.kind, record.spec)


# What a record must meet for HQ to delete what it describes: one whose
# connection only reads is forgotten, so its type is all there is to ask.
REMOVABLE = (replace(acting(OperationRequest.Action.DELETE)[0], applies=lambda record: not forgotten(record)),)


def declaring(each: Declaration) -> tuple[Need, ...]:
    """What ``each`` must meet to be written: one HQ would act on, saved
    switched on, needs what acting on it does."""

    return (OF_ITS_SOURCE, *((STAYS, PUBLIC_DNS, WRITABLE) if each.enabled else ()))
