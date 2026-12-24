from typing import TYPE_CHECKING, override

from django.apps import AppConfig

if TYPE_CHECKING:
    from collections.abc import Mapping

    from hq.platform.application.run_readings import StatedKind

    from .observations import ObservationSpec

READ_REQUEST = "Read request"
DASHBOARD = "Dashboard"


class ControlPlaneConfig(AppConfig):
    name = "hq.domains.control_plane"
    label = "control_plane"
    verbose_name = "Infrastructure Control Plane"

    @override
    def ready(self):
        from hq.platform.application.approvals import (
            AUDIT_LABEL as APPROVAL_AUDIT_LABEL,
            audit_subject as approval_subject,
        )
        from hq.platform.application.doors import hq_asks, is_hq
        from hq.platform.application.entity_links import record_name
        from hq.platform.application.reading_due import TOLD
        from hq.platform.application.references import Kind, Reference
        from hq.platform.application.run_readings import declare
        from hq.platform.core.audit import OPERATION_AUDIT_TYPE, register_audit

        # The stored readings and when each is next due live in modules only
        # their stores import, so the app registers them here.
        from . import provider_inventory, reading_due  # noqa: F401
        from .models import (
            ApprovalRequest,
            CapabilityRule,
            DashboardConfiguration,
            DashboardMachine,
            DashboardRefreshRequest,
            ManagedResource,
            NotManaged,
            OperationRequest,
            ReadRequest,
            SealedSecret,
        )
        from .playbook_models import AdoptedCatalog, SourceProposal

        # A run's readings are worded by the swept readings' specs, then by the kinds only a playbook states.
        declare(_swept_kinds)
        declare(_stated_kinds)
        TOLD.connect(_rows_compared, dispatch_uid="sweep_compare")
        register_audit(
            ManagedResource,
            "Managed resource",
            connection=_resource_connection,
            redact_for=_withheld_fields,
            subject=lambda resource: Reference(Kind.RESOURCE, resource.key),
            named=lambda resource: record_name(resource.kind, resource.spec or {}, resource.key),
        )
        register_audit(
            OperationRequest,
            OPERATION_AUDIT_TYPE,
            # A worker taking it up: how it ended has a row of its own (``resource_operations.end``).
            observation=("state", "claimed_by", "claimed_at"),
            own=lambda operation: (
                operation.approval_id is None and is_hq(operation.requested_actor, operation.requested_interface)
            ),
            connection=lambda operation: _resource_connection(operation.resource),
            subject=lambda operation: Reference(Kind.RESOURCE, operation.resource.key),
            # HQ's own upkeep, once ended, only ever goes (``host_work.prune_audit``).
            unrecorded=lambda operation: operation.routine,
        )
        # An operator's choice that a record stays unmanaged, and its reversal.
        register_audit(NotManaged, "Not managed")
        # Who asked for a held change, who agreed to it and when.
        register_audit(
            ApprovalRequest,
            APPROVAL_AUDIT_LABEL,
            subject=approval_subject,
        )
        # Who asked for a connection to be read now, and when. What HQ asks of
        # itself is no event: what an event made due it says itself, and what
        # a reading found changed is a row of its own.
        register_audit(
            ReadRequest,
            READ_REQUEST,
            connection=lambda request: request.connection_ref,
            unrecorded=lambda request: request.by_hq,
        )
        # Who asked for a dashboard panel to be read now, filed with the other
        # asks for a reading, so the log's one toggle shows or hides them all.
        register_audit(
            DashboardRefreshRequest,
            READ_REQUEST,
            observation=("completed_at",),
            unrecorded=lambda _request: hq_asks(),
        )
        # What the dashboard shows, and on which machines, under one label.
        register_audit(DashboardConfiguration, DASHBOARD)
        register_audit(
            DashboardMachine,
            DASHBOARD,
            subject=lambda placement: Reference(Kind.RESOURCE, placement.machine.key),
        )
        # What a scan found in the automation source, and who rejected it, under the source's key.
        register_audit(
            SourceProposal,
            "Playbook scan result",
            subject=lambda proposal: Reference(Kind.RESOURCE, proposal.operation.resource.key),
        )
        # Which commit of it became the catalog HQ runs from, and who adopted it.
        register_audit(AdoptedCatalog, "Adopted playbooks", subject=_source)
        # An operator's rule for what one agent may run.
        register_audit(CapabilityRule, "Capability policy")
        # A secret handed to one resource: that it was set, never what it holds.
        register_audit(
            SealedSecret,
            "Sealed secret",
            redact=("sealed",),
            subject=lambda secret: Reference(Kind.RESOURCE, secret.resource.key),
        )


def _source(_catalog):
    # Imported once an adoption is audited, so the app's start loads no validation library.
    from hq.platform.application.automation_sources import SOURCE_KEY
    from hq.platform.application.references import Kind, Reference

    return Reference(Kind.RESOURCE, SOURCE_KEY)


def _withheld_fields(resource) -> tuple[str, ...]:
    """The spec of a withheld kind is logged as changed, never with its values."""

    from .providers import spec_withheld

    return ("spec",) if spec_withheld(resource.kind) else ()


def _resource_connection(resource) -> str:
    """The connection a resource's work goes through, from its spec."""

    spec = resource.spec if isinstance(resource.spec, dict) else {}
    return str(spec.get("connection_ref", "") or "")


def _swept_kinds() -> Mapping[str, ObservationSpec]:
    """The swept readings' specs, by kind, reached once a run is worded, so
    starting the app loads no reading's schema."""

    from .observations import OBSERVATIONS

    return OBSERVATIONS


def _stated_kinds() -> dict[str, StatedKind]:
    """The readings only a playbook states, by kind."""

    from hq.platform.application import app_releases, app_update_approval, host_recap

    return {
        app_releases.PULLED: app_update_approval.PULLED_KIND,
        app_releases.RECEIPT: app_update_approval.RECEIPT_KIND,
        host_recap.RECAP: host_recap.RECAP_KIND,
    }


def _rows_compared(**told):
    """Say where the rows of a pass and the verdict it was told part."""

    from hq.platform.application.sweep_compare import compared

    compared(**told)
