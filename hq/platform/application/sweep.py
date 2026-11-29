"""Recording what the controller found, and taking on what it may.

Two steps that must happen together and belong to different owners:
`inventory` stores a sweep, `zones` knows which of its records fall inside a
domain HQ is responsible for. Either reaching into the other makes the two
import each other, so the composition lives above both.
"""

import logging
from typing import Any

from django.db import transaction

from hq.platform.core import bindings
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission
lazy from hq.domains.control_plane.observations.github import REPOSITORY_KIND
lazy from hq.domains.control_plane.observations.host import UNIT_KIND
lazy from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, IMAGE_KIND, RUNTIME_KIND
lazy from hq.domains.control_plane.observations.public_registry import IMAGE_KIND as REGISTRY_IMAGE_KIND

from .adoption import adopt_discovered, unmanaged
from .inventory import (
    confirm_observed,
    record_inventory,
    retire_departed,
)
from .read_requests import askers, settle_read_requests
from .zones import RECORD_KIND, adopt_discovered_records
lazy from . import automation_adoption, host_sections, problems, release_snapshots
lazy from .automation_sources import SCAN, scan_when_due
lazy from .cadence import ask
lazy from .first_seen import look_due
lazy from .public_registry import registry_due

logger = logging.getLogger("severino.sweep")
# The capability a sweep's adoption is, run by HQ itself.
ADOPT = "infrastructure.resource.adopt"


# Held here because the guarantee is about the pair: a failure partway through
# adopting takes the stored sweep with it rather than leave declarations
# describing a world nothing recorded.
@transaction.atomic
def record_sweep(payload: dict[str, Any], *, admitted: Admitted) -> dict[str, Any]:
    """Store a controller sweep, then adopt what it revealed."""

    report = admission(admitted)
    principal = report.principal
    result = record_inventory(payload, controller_id=report.controller_id, asked=askers(payload))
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
            adopted += adopt_discovered(kind, principal=principal)["adopted"]
        # Records last, and separately, because they are the one kind whose
        # adoption is scoped by something other than the credential: a record
        # belongs to a domain, so `zones` takes the ones inside domains HQ holds.
        # Run after the loop above so a zone adopted moments ago already counts,
        # otherwise its records would wait a whole sweep for no reason.
        adopted += adopt_discovered_records(principal=principal)["adopted"]
    # The adopted playbooks' records, as the catalog adopted now says.
    with bindings.audit_operation(operation=automation_adoption.ADOPT, principal=principal):
        automation_adoption.derive_records(principal=principal)
    # What each host section derives from the readings just stored, and a
    # playbook source whose branch moved is scanned again.
    for descriptor in host_sections.HOST_DOMAINS:
        if descriptor.swept:
            host_sections.load(descriptor.swept)(payload.keys(), principal=principal)
    if REPOSITORY_KIND in payload:
        # HQ's own act too, so the scan's rows say HQ asked for it.
        with bindings.audit_operation(operation=SCAN, principal=principal):
            scan_when_due(principal=principal)
    # And everything already declared that the sweep just found unchanged, so
    # a declaration nothing touched still reads as observed.
    confirmed = confirm_observed(payload)
    # And the containers the sweep no longer lists at all, which were deleted.
    retired = retire_departed(payload)
    settle_read_requests()
    # What HQ reads of itself, kept onto the release production just went
    # live with, once the readings are newer than it.
    if {REPOSITORY_KIND, UNIT_KIND, RUNTIME_KIND} & payload.keys():
        with bindings.audit_operation(operation=release_snapshots.TAKE, principal=principal):
            release_snapshots.settle(repository_read=REPOSITORY_KIND in payload)
    # An image or a digest the containers just stored name and HQ has not
    # read is read in minutes, not tomorrow.
    if (CONTAINER_KIND in payload or IMAGE_KIND in payload) and registry_due():
        ask(reads=(REGISTRY_IMAGE_KIND,))
    _note_open_problems()
    return {**result, "adopted": adopted, "confirmed": confirmed, "retired": retired}


def _note_open_problems() -> None:
    """Record what is open now that the report is stored, so a problem can
    say since when. A report is stored whether or not this can be."""

    try:
        if look_due():
            with transaction.atomic():
                problems.note_open_problems()
    except Exception:  # a look that fails must not lose the report
        logger.exception("The open problems could not be recorded after a report.")


def _adoptable_kinds() -> tuple[str, ...]:
    """Every kind currently sitting unadopted, in a stable order.

    Read from what the sweep just recorded rather than named here, so this
    cannot fall behind the provider registry.
    """

    # Everything except records, which `zones` adopts by domain rather than one
    # at a time. Domains are in, through a connection that manages.
    return tuple(sorted({item.kind for item in unmanaged()} - {RECORD_KIND}))
