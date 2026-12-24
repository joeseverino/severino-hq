"""Recording what the controller found, and taking on what it may.

Two steps of one report that belong to different owners:
`inventory` stores a sweep, `zones` knows which of its records fall inside a
domain HQ is responsible for. Either reaching into the other makes the two
import each other, so the composition lives above both.
"""

import logging
from collections.abc import Callable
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
from .read_requests import askers, settle_read_requests
from .zones import RECORD_KIND, adopt_discovered_records
lazy from . import (
    agent_access,
    app_update_open,
    automation_adoption,
    host_sections,
    problems,
    release_snapshots,
    sweep_verdict,
)
lazy from .automation_sources import PREVIEW_HEAD, SCAN, preview_heads, scan_when_due
lazy from .first_seen import look_due
lazy from .instance_rows import close_ended
lazy from .public_registry import list_subjects

logger = logging.getLogger("severino.sweep")
# The capability a sweep's adoption is, run by HQ itself.
ADOPT = "infrastructure.resource.adopt"


# Each step is a transaction of its own that holds SQLite's write lock only
# from its first write (``database.serialized``), so a person's write waits at
# most for one step, never for the whole sweep. The stored sweep commits first:
# every step after it derives from what is stored, and the next sweep derives
# it again, so one that fails leaves declarations that describe a recorded
# world, behind by at most one sweep.
def record_sweep(payload: dict[str, Any], *, admitted: Admitted) -> dict[str, Any]:
    """Store a controller sweep, then adopt what it revealed."""

    report = admission(admitted)
    principal = report.principal
    result = serialized(partial(_store, payload, report.controller_id))
    serialized(partial(sweep_verdict.reported, payload, report.controller_id))
    # After the sweep is stored: adoption reads each spec back out of the
    # records just recorded, so every declaration it writes starts equal to
    # what the controller found and the first reconcile is a no-op.
    #
    # Only what a connection that manages reached. A connection that only
    # observes adopts nothing, and a record an operator stopped managing stays
    # out. See ``application.adoption``.
    adopted: list[str] = []
    # HQ's own act inside the controller's report, so its rows say HQ took
    # the records on, as an adoption a person asks for says who did.
    with bindings.audit_operation(operation=ADOPT, principal=principal):
        for kind in _adoptable_kinds():
            adopted += serialized(partial(adopt_discovered, kind, principal=principal))["adopted"]
        # Records last, and separately, because they are the one kind whose
        # adoption is scoped by something other than the credential: a record
        # belongs to a domain, so `zones` takes the ones inside domains HQ holds.
        # Run after the loop above so a zone adopted moments ago already counts,
        # otherwise its records would wait a whole sweep for no reason.
        adopted += serialized(partial(adopt_discovered_records, principal=principal))["adopted"]
    # The adopted playbooks' records, as the catalog adopted now says.
    with bindings.audit_operation(operation=automation_adoption.ADOPT, principal=principal):
        serialized(partial(automation_adoption.derive_records, principal=principal))
    # HQ's API in Pocket ID, as the catalog this release composes says.
    with bindings.audit_operation(operation=agent_access.DECLARE, principal=principal):
        serialized(partial(agent_access.declare, principal=principal))
    # What each host section derives from the readings just stored, and a
    # playbook source whose branch moved is scanned again and previewed.
    for descriptor in host_sections.HOST_DOMAINS:
        if descriptor.swept:
            serialized(partial(host_sections.load(descriptor.swept), payload.keys(), principal=principal))
    if REPOSITORY_KIND in payload:
        # HQ's own act too, so the scan's rows say HQ asked for it.
        with bindings.audit_operation(operation=SCAN, principal=principal):
            serialized(partial(scan_when_due, principal=principal))
        # And a playbook that previews each head is previewed at a new one.
        with bindings.audit_operation(operation=PREVIEW_HEAD, principal=principal):
            serialized(partial(preview_heads, principal=principal))
    # A fix whose checks a read of its pull request holds passed is previewed,
    # as the person who pressed it.
    if PULL_REQUEST_KIND in payload:
        serialized(app_update_open.fixes_due)
    # And everything already declared that the sweep just found unchanged, so
    # a declaration nothing touched still reads as observed.
    confirmed = serialized(partial(confirm_observed, payload))
    # And the containers the sweep no longer lists at all, which were deleted.
    retired = serialized(partial(retire_departed, payload))
    serialized(settle_read_requests)
    # Each release's deployment once it ended, and what HQ reads of itself,
    # kept onto the release production just went live with, once the readings
    # are newer than it.
    if {REPOSITORY_KIND, UNIT_KIND, RUNTIME_KIND} & payload.keys():
        with bindings.audit_operation(operation=release_snapshots.TAKE, principal=principal):
            serialized(release_snapshots.settle)
    # What the readings just stored name and HQ has not looked up is due now.
    list_subjects()
    _settle("The open problems could not be recorded after a report.", _note_open_problems)
    # After them: a fix has cleared its problem once a look since no longer holds it.
    _settle("The workflows that ended could not be closed after a report.", close_ended)
    return {**result, "adopted": adopted, "confirmed": confirmed, "retired": retired}


def _store(payload: dict[str, Any], controller_id: str) -> dict[str, Any]:
    """Store the sweep, and with it when each reading it took is next due."""

    result = record_inventory(payload, controller_id=controller_id, asked=askers(payload))
    sweep_verdict.rows_reported(payload, read_at(controller_id))
    return result


def _settle(failed: str, work: Callable[[], object]) -> None:
    """Run ``work`` on what the report stored, which stays stored whether or not this can be done."""

    try:
        work()
    except Exception:
        logger.exception(failed)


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
    """True when the kind keeps its own clock and was neither due nor asked for: nothing was asked of the provider, and
    HQ keeps the last records and when they were read.
    """
    retry_at: RetryMoment
    """The moment the provider that refused the whole read named for asking again; absent where it named none."""
    left_unread: list[Annotated[str, Field(max_length=255)]]
    """The kind's subjects, as its provider names each (a repository), that the pass left unread because its request
    allowance ran low. The next pass reads them.
    """


type Inventory = Annotated[dict[str, KindReport], Field(description="One pass's readings, by kind name.")]
