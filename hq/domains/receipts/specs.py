"""The receipts' file commands and resource, declared on its domain in application/domains.py."""

from functools import partial

from django.db.models import Q

from hq.domains.expenses.models import Expense
from hq.domains.receipts import services as receipts
from hq.domains.receipts.services import ReceiptRecord, ReceiptRow
from hq.platform.application.contracts import Effect
from hq.platform.application.domains import records_of
from hq.platform.application.integration_specs import (
    CapabilitySpec,
    DetailRead,
    Kept,
    ListRead,
    ListSort,
    ListToggle,
    ResourceSpec,
)
from hq.platform.application.labels import adding
from hq.platform.application.records.commands import acts_on
from hq.platform.application.records.fields import RecordId
from hq.platform.application.records.saves import as_sent
from hq.platform.application.resources import BoundedQuery, SearchText
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability

from .models import Receipt

_FILE_NOTES = (
    "Refuse base64 text longer than the size limit allows, before decoding it.",
    "Refuse a file over the limit, or of a type a receipt cannot be.",
    "Record the file's name, size and SHA-256 digest; its bytes are kept only as the receipt's file.",
)


def capabilities() -> tuple[CapabilitySpec, ...]:
    # A receipt's file arrives only through an operator in the browser or at
    # the host (security.HELD_ONLY_AT), though a token may read the schema.
    authority = (records_of("receipts").write, Capability.UPLOAD_RECEIPT)
    return (
        CapabilitySpec(
            receipts.UPLOAD,
            "Keep a receipt's file, out of reach of any public address, with its details.",
            Effect.REMOTE_WRITE,
            authority,
            receipts.ReceiptUploadCommand,
            receipts.upload_receipt,
            subject_resource="receipts",
            execution_notes=_FILE_NOTES,
            label=adding("receipt"),
        ),
        CapabilitySpec(
            receipts.REPLACE,
            "",
            Effect.REMOTE_WRITE,
            authority,
            receipts.ReceiptUploadCommand,
            receipts.replace_receipt,
            acts_on(records_of("receipts")),
            keeps=Kept(partial(as_sent, command=receipts.ReceiptMetadataCommand), always_sent=frozenset({"file"})),
            execution_notes=_FILE_NOTES,
            label="Replace a receipt's file",
        ),
    )


class ReceiptQuery(BoundedQuery):
    query: SearchText = None


def _unlinked() -> tuple[tuple[int, ...], tuple[int, ...]]:
    """A receipt matched to nothing, kept, and one that proves an expense, left out."""

    proof = Expense.objects.create(date="2030-01-02", vendor="Example Host", item="Hosting")
    kept = Receipt.objects.create(vendor="Example Host")
    return (kept.pk,), (Receipt.objects.create(vendor="Example Host", related_expense=proof).pk,)


UNLINKED = ListToggle(
    "unlinked",
    "No expense or asset",
    "True for only the receipts matched to no expense and no asset.",
    Q(related_expense__isnull=True, related_asset__isnull=True),
    _unlinked,
)


# Each order the list is read in, the first where none is asked.
SORTS = (
    *ListSort.both("-uploaded_at", "Recently uploaded", "Least recently uploaded"),
    *ListSort.both("vendor", "Vendor"),
    *ListSort.both("date", "Oldest receipt date", "Newest receipt date"),
    *ListSort.both("amount", "Lowest amount", "Highest amount"),
    *ListSort.both("original_filename", "File"),
)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "receipts",
            "Receipts",
            "Receipt metadata without file contents, storage paths, or URLs.",
            Capability.READ,
            listing=ListRead(receipts.list_receipts, ReceiptQuery, ReceiptRow, sorts=SORTS, toggles=(UNLINKED,)),
            detail=DetailRead(receipts.get_receipt, ReceiptRecord, example=1),
            identifier="id",
            identifier_type=RecordId,
            search=SearchDefinition.of(
                Receipt,
                "pk",
                ("notes",),
                identifiers=("original_filename",),
                timestamp_field="date",
            ),
            web_route="receipts:list",
        ),
    )
