"""A record's story: every audit row about it, oldest first.

The one read the audit page's record filter and a record's own page share. The
log is append-only, so a row from before ``subject`` existed is found by its
object type and id.
"""

from contextlib import suppress

from django.db.models import Model, Q, QuerySet

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.platform.core.audit import audit_events, audited_labels
from hq.platform.core.models import AuditLog, named_in
lazy from hq.platform.application.references import reference_to


def record_timeline(*keys: str) -> QuerySet[AuditLog]:
    """Every audit row about the records ``keys`` name, or the workflows of
    them, in the order they were written."""

    labels = audited_labels()
    approvals = [str(pk) for pk in ApprovalRequest.objects.filter(resource_key__in=keys).values_list("pk", flat=True)]
    resources = [str(pk) for pk in ManagedResource.objects.filter(key__in=keys).values_list("pk", flat=True)]
    works = OperationRequest.objects.filter(Q(resource__key__in=keys) | Q(instance__key__in=keys))
    operations = [str(pk) for pk in works.values_list("pk", flat=True)]
    about = (
        named_in("subject", keys)
        | Q(object_type=labels[ManagedResource], object_id__in=resources)
        | Q(object_type=labels[OperationRequest], object_id__in=operations)
        | Q(object_type=labels[ApprovalRequest], object_id__in=approvals)
        # An approval's rows and a queued request's controller work each run
        # under the record's own id.
        | Q(operation_id__in=[*approvals, *operations])
    )
    return audit_events().filter(about).order_by("created_at", "pk")


def row_timeline(row: Model) -> QuerySet[AuditLog]:
    """Every audit row about ``row``, a record its model's ``register_audit``
    audits: its own, and each whose subject names it where its model declares
    ``referable``, in the order they were written."""

    label = audited_labels().get(type(row))
    if label is None:
        raise LookupError(f"{type(row).__name__} is not audited, so it has no history (register_audit).")
    if row.pk is None:
        # Not saved yet, so nothing has happened to it.
        return audit_events().none()
    about = Q(object_type=label, object_id=str(row.pk))
    # A row of a model that declares ``referable`` is named by others' rows too.
    with suppress(LookupError):
        about |= named_in("subject", [str(reference_to(row))])
    return audit_events().filter(about).order_by("created_at", "pk")
