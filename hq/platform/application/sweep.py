"""Recording what the controller found, and taking on what it may.

Two steps of one report that belong to different owners:
`inventory` stores a sweep, `zones` knows which of its records fall inside a
domain HQ is responsible for. Either reaching into the other makes the two
import each other, so the composition lives above both.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from functools import partial
from typing import Annotated, Any, NotRequired, Required, TypedDict

from pydantic import Field, WithJsonSchema

from hq.domains.control_plane.bridge_names import Enumeration, FailureClass, Refusal
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.core import bindings
from hq.platform.core.database import serialized
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission
lazy from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND
lazy from hq.domains.control_plane.observations.host import UNIT_KIND
lazy from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
lazy from hq.domains.control_plane.providers import STORED_KINDS
lazy from hq.domains.control_plane.reading_parts import parts_of

from .adoption import adopt_discovered, unmanaged
from .inventory import (
    confirm_observed,
    read_at,
    record_inventory,
    retire_departed,
)
from .read_requests import askers
from .security import Principal
from .zones import RECORD_KIND, adopt_discovered_records
lazy from . import (
    agent_access,
    app_update_open,
    automation_adoption,
    plugins,
    problems,
    release_snapshots,
    sweep_verdict,
)
lazy from .automation_heads import preview_heads
lazy from .automation_sources import SCAN, scan_when_due
lazy from .first_seen import look_due
lazy from .instance_rows import close_ended
lazy from .public_registry import list_subjects
lazy from .section_declarations import load

logger = logging.getLogger("severino.sweep")
# The capability a sweep's adoption is, run by HQ itself.
ADOPT = "infrastructure.resource.adopt"


# Each step is a transaction of its own that holds SQLite's write lock only
# from its first write (``database.serialized``), so a person's write waits at
# most for one step, never for the whole sweep. The stored sweep commits first
# and is all the rest depend on: each derives from what is stored, never from
# what another step answered, so one that fails stops no other, is kept on
# Errors with its traceback (``server_errors``), and is tried again by the
# next sweep.
def record_sweep(payload: dict[str, Any], *, admitted: Admitted) -> dict[str, Any]:
    """Store a controller sweep, then adopt what it revealed."""

    report = admission(admitted)
    answer = {**serialized(partial(_store, payload, report.controller_id)), "adopted": [], "retired": []}
    for operation, step in _after(payload, report.principal, answer):
        # HQ's own act inside the controller's report, so its rows say HQ did
        # it, as the same act a person asks for says who did.
        with bindings.audit_operation(operation=operation, principal=report.principal) if operation else nullcontext():
            _settle(step)
    return answer


def _after(
    payload: dict[str, Any], principal: Principal, answer: dict[str, Any]
) -> Iterator[tuple[str, Callable[[], object]]]:
    """Each step after the stored sweep, with the act of HQ's own it is, ""
    for none. One comes after another only to see now what that one wrote,
    where the next sweep would."""

    def adopt(discover: Callable[..., dict[str, Any]], *kind: str) -> None:
        answer["adopted"] += serialized(partial(discover, *kind, principal=principal))["adopted"]

    def retire() -> None:
        answer["retired"] = serialized(partial(retire_departed, payload))

    def section(swept: str) -> None:
        serialized(partial(load(swept), payload.keys(), principal=principal))

    # After the sweep is stored: adoption reads each spec back out of the
    # records just recorded, so every declaration it writes starts equal to
    # what the controller found and the first reconcile is a no-op.
    #
    # Only what a connection that manages reached. A connection that only
    # observes adopts nothing, and a record an operator stopped managing stays
    # out. See ``application.adoption``.
    for kind in _settle(_adoptable_kinds) or ():
        yield ADOPT, partial(adopt, adopt_discovered, kind)
    # Records last, and separately, because they are the one kind whose
    # adoption is scoped by something other than the credential: a record
    # belongs to a domain, so `zones` takes the ones inside domains HQ holds,
    # one adopted moments ago included.
    yield ADOPT, partial(adopt, adopt_discovered_records)
    # The adopted playbooks' records, as the catalog adopted now says.
    derive = partial(automation_adoption.derive_records, principal=principal)
    yield automation_adoption.ADOPT, partial(serialized, derive)
    # HQ's API in Pocket ID, as the catalog this release composes says.
    yield agent_access.DECLARE, partial(serialized, partial(agent_access.declare, principal=principal))
    # What each host section derives from the readings just stored, and a
    # playbook source whose branch moved is scanned again and previewed.
    for descriptor in plugins.composition().sections:
        if descriptor.swept:
            yield "", partial(section, descriptor.swept)
    if REPOSITORY_KIND in payload:
        yield SCAN, partial(serialized, partial(scan_when_due, principal=principal))
        # And a playbook that previews each head is previewed at a new one.
        yield "", partial(serialized, preview_heads)
    # A fix whose checks a read of its pull request holds passed is previewed,
    # as the person who pressed it.
    if PULL_REQUEST_KIND in payload:
        yield "", partial(serialized, app_update_open.fixes_due)
    # And everything already declared that the sweep just found unchanged, so
    # a declaration nothing touched still reads as observed.
    yield "", partial(serialized, partial(confirm_observed, payload))
    # And the containers the sweep no longer lists at all, which were deleted.
    yield "", retire
    # Each release's deployment once it ended, and what HQ reads of itself,
    # kept onto the release production just went live with, once the readings
    # are newer than it.
    if {REPOSITORY_KIND, UNIT_KIND, RUNTIME_KIND} & payload.keys():
        yield release_snapshots.TAKE, partial(serialized, release_snapshots.settle)
        yield "", partial(serialized, sweep_verdict.ask_for_release)
    # What the readings just stored name and HQ has not looked up is due now.
    yield "", list_subjects
    yield "", _note_open_problems
    # After them: a fix has cleared its problem once a look since no longer holds it.
    yield "", close_ended


def _store(payload: dict[str, Any], controller_id: str) -> dict[str, Any]:
    """Store the sweep, and with it when each reading it took is next due."""

    result = record_inventory(payload, controller_id=controller_id, asked=askers(payload))
    sweep_verdict.rows_reported(payload, read_at(controller_id))
    return result


def _settle[T](work: Callable[[], T]) -> T | None:
    """What ``work`` answers on what the report stored, which stays stored whether or not this can be done."""

    try:
        return work()
    except Exception:
        logger.exception("A step after a controller's report failed.", extra={"event": "sweep.step.failed"})
        return None


def _note_open_problems() -> None:
    """Record what is open now, so a problem can say since when."""

    if look_due():
        problems.note_open_problems()


def _adoptable_kinds() -> tuple[str, ...]:
    """Every kind currently sitting unadopted, in a stable order.

    Read from what the sweep just recorded rather than named here, so this
    cannot fall behind the provider registry.
    """

    # Everything except records, which `zones` adopts by domain rather than one
    # at a time. Domains are in, through a connection that manages.
    return tuple(sorted({item.kind for item in unmanaged()} - {RECORD_KIND}))


# Left out by a report that has none.
RetryMoment = Annotated[str, WithJsonSchema({"type": "string", "format": "date-time", "x-omitzero": True})]


# Filed under the registry's component of the name, which ``bridge_names``
# cannot import beneath the registry.
READING_PART = Enumeration(
    "A part a reading is read in, as HQ's registry declares them; empty for the whole reading. HQ stores a "
    "refusal only for a part the kind declares.",
    lambda: sorted({part for kind in STORED_KINDS for part in parts_of(kind)}),
    "Part",
    blank="PartWhole",
)
type ReadingPartName = Annotated[str, READING_PART]


@MESSAGE
class RefusedPart(TypedDict):
    """One declared part of a reading that was refused: which part, why, and on what ("" scope for all of it)."""

    part: ReadingPartName
    connection_ref: str
    scope: str
    refusal: FailureClass
    reason: str
    """HQ's words for what failed."""
    detail: NotRequired[str]
    """The cause's own text, kept apart from the reason; empty for none."""
    address: NotRequired[str]
    retry_at: NotRequired[RetryMoment]
    """The moment the provider named for asking again; absent where it named none."""


@MESSAGE
class KindReport(TypedDict, total=False):
    ok: Required[bool]
    unconnected: bool
    """True when nothing this controller holds can read the kind."""
    records: Required[
        list[
            Annotated[
                dict[str, Any],
                Field(
                    description="One record of the kind; Django validates it against that kind's observation schema.",
                    json_schema_extra={"x-go-type": "any"},
                ),
            ]
        ]
    ]
    error: str
    """HQ's words for what failed."""
    detail: str
    """The cause's own text, kept apart from the error; empty for none."""
    refusal: Refusal
    refused_parts: list[RefusedPart]
    carried: bool
    """True when the pass had nothing newer of the kind than HQ holds, which answers whoever asked for it: HQ keeps the
    last records and when they were read. A kind whose read did not stand is left out of the inventory instead.
    """
    retry_at: RetryMoment
    """The moment the provider that refused the whole read named for asking again; absent where it named none."""
    left_unread: list[Annotated[str, Field(max_length=255)]]
    """The kind's subjects, as its provider names each (a repository), that the pass left unread: its request
    allowance ran low, or it had nowhere to hand a run off to. They are still owed to whoever asked.
    """


type Inventory = Annotated[dict[str, KindReport], Field(description="One pass's readings, by kind name.")]
