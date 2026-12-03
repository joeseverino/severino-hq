"""Receipt metadata and protected-upload application services."""

import base64
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.db import transaction
from pydantic import Field

from hq.domains.assets.models import Asset
from hq.domains.expenses.models import Expense
from hq.domains.receipts.models import Receipt
from hq.domains.receipts.validation import (
    ALLOWED_RECEIPT_CONTENT_TYPES,
    FILE_TYPE_LABELS,
    MAX_RECEIPT_BYTES,
    validate_receipt_file,
)
from hq.platform.application.answer_fields import CallMessage, PageUrl, UpdatedAt
from hq.platform.application.command_fields import (
    Checked,
    Day,
    Describe,
    Names,
    Reason,
    RequiredText,
    Upload,
    stored_in,
)
from hq.platform.application.describe import listed
from hq.platform.application.entity_links import entity_link
from hq.platform.application.integration_specs import Kept, keeps
from hq.platform.application.projection import listing
from hq.platform.application.record_errors import RecordNotFound
from hq.platform.application.records.fields import Notes, RecordId
from hq.platform.application.records.saves import Created, Held, as_sent, found, held, row, written
from hq.platform.application.references import Kind
from hq.platform.application.security import Principal
from hq.platform.application.ui import ended
from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog
lazy from hq.platform.application.projection import iso

UPLOAD = "receipt.upload"
REPLACE = "receipt.replace"
# The record capability application.records.commands derives from the domain's declaration.
UPDATE = "receipt.update"

_RECEIPT = Held("That receipt was not found.", "That receipt changed after it was read.")


# The records a receipt is matched to, as its command writes them and its row reads them back.
type ReceiptExpense = Annotated[
    RecordId | None,
    Names("expenses", key="id"),
    Describe("The expense this receipt proves.", api="Its id; null for none."),
]
type ReceiptAsset = Annotated[
    str | None, Names("assets"), Describe("The asset this receipt is for.", api="Its slug; null for none.")
]


@dataclass(frozen=True, slots=True)
class ReceiptMetadataCommand:
    vendor: Annotated[str, Describe("Who issued the receipt.")] = ""
    date: Annotated[Day | None, Describe("The date on the receipt.")] = None
    amount: Annotated[Decimal, Describe("The amount it shows.")] = Decimal("0.00")
    notes: Notes = ""
    related_expense: Annotated[ReceiptExpense, Field(title="Expense")] = None
    related_asset: Annotated[ReceiptAsset, Field(title="Asset")] = None


def _decoded(data: object) -> object:
    """``data`` decoded from base64, refusing a character outside its
    alphabet, which the standard decoder drops; anything but text is left
    for ``bytes`` to refuse."""

    return base64.b64decode(data, validate=True) if isinstance(data, str | bytes) else data


# The file a receipt keeps: what its form's picker offers, and what a call may send.
RECEIPT_FILE = Upload(max_bytes=MAX_RECEIPT_BYTES, accepts=tuple(ALLOWED_RECEIPT_CONTENT_TYPES))


@dataclass(frozen=True, slots=True)
class ReceiptFile:
    """A receipt's file as JSON carries it. Its bytes are stored as the
    receipt's file and nowhere else: the audit trail and a response name it by
    its name, size and digest."""

    name: RequiredText
    content_type: str
    content: Annotated[
        bytes,
        Checked(_decoded, Reason("base64", "must be base64"), mode="before"),
        Field(json_schema_extra={"format": "base64"}),
        Field(description="The file's bytes, base64-encoded."),
    ]


@stored_in(Receipt)
@dataclass(frozen=True, slots=True, kw_only=True)
class ReceiptUploadCommand(ReceiptMetadataCommand):
    file: Annotated[
        ReceiptFile,
        RECEIPT_FILE,
        Describe(f"The receipt: a PDF or image, up to {MAX_RECEIPT_BYTES // (1024 * 1024)} MB."),
    ]


def _stored(current_id: int) -> dict[str, Any]:
    receipt = found(Receipt, _RECEIPT, {"pk": current_id})
    return as_sent(receipt, ReceiptMetadataCommand, {"related_expense": "id", "related_asset": "slug"})


# What changing a receipt keeps; a replacement always sends its file.
_KEPT = Kept(_stored)
_REPLACED = Kept(_stored, always_sent=frozenset({"file"}))


def serialize_receipt(receipt: Receipt) -> ReceiptRow:
    expense, asset = receipt.related_expense, receipt.related_asset
    return row(
        receipt,
        ReceiptRow,
        expense_item=expense.item if expense else "",
        asset_name=asset.item_name if asset else "",
    )


def stored_file(receipt: Receipt) -> Path | None:
    """The receipt's file on this host's disk, or None when it has none, is
    kept where HQ cannot open it, or is missing."""

    if not receipt.file:
        return None
    try:
        path = Path(receipt.file.path)
    except ValueError, NotImplementedError:
        return None
    return path if path.is_file() else None


def served_type(content_type: str) -> str:
    """The type a receipt's file goes out as, from the type stored with it.
    Never guessed from the filename, which the uploader chooses: the stored
    type, only if it is one HQ agreed to accept; anything else, including a
    blank left by an older upload, is an opaque byte stream."""

    stored = (content_type or "").strip().lower()
    return stored if stored in ALLOWED_RECEIPT_CONTENT_TYPES else "application/octet-stream"


def get_receipt(identifier: int) -> ReceiptRecord:
    """One receipt by its id, with what its page names."""

    receipt = Receipt.objects.select_related("related_expense", "related_asset").filter(pk=identifier).first()
    if receipt is None:
        raise RecordNotFound("No receipt has that id.")
    expense = receipt.related_expense
    return {
        **serialize_receipt(receipt),
        "url": entity_link(Kind.RECEIPT, str(receipt.pk)).url,
        "file": "stored" if stored_file(receipt) else "missing" if receipt.file else "none",
        "file_type_label": receipt.file_type,
        "expense_label": expense.label if expense else "",
        "expense_date": iso(expense.date) if expense else None,
    }


def list_receipts(*, limit: int = 50) -> dict[str, Any]:
    """List receipt metadata without file contents, storage paths, or URLs."""

    rows = Receipt.objects.select_related("related_expense", "related_asset")
    # In the order its list read asks, the first it declares when none is asked.
    return listing(rows, serialize_receipt, order=(), limit=limit)


def _relations(command: ReceiptMetadataCommand):
    try:
        expense = Expense.objects.get(pk=command.related_expense) if command.related_expense is not None else None
        asset = Asset.objects.get(slug=command.related_asset) if command.related_asset else None
    except (Expense.DoesNotExist, Asset.DoesNotExist) as exc:
        raise RecordNotFound("A related expense or asset was not found.") from exc
    return expense, asset


def _received(file: ReceiptFile) -> tuple[UploadedFile, str]:
    """The file as an upload the receipt rules hold, and its SHA-256 digest."""

    upload = SimpleUploadedFile(file.name, file.content, content_type=file.content_type)
    validate_receipt_file(upload)
    return upload, hashlib.sha256(file.content).hexdigest()


def _save(
    command: ReceiptMetadataCommand,
    *,
    current_id: int,
    expected_updated_at: str | None,
    sent: frozenset[str] | None,
    upload: UploadedFile | None = None,
) -> Receipt:
    receipt = held(Receipt, _RECEIPT, {"pk": current_id}, expected_updated_at)
    values = written(command, sent)
    expense, asset = _relations(command)
    if upload is not None:
        _hold_file(receipt, upload)
    for field in ("vendor", "date", "amount", "notes"):
        if field in values:
            setattr(receipt, field, values[field])
    if "related_expense" in values:
        receipt.related_expense = expense
    if "related_asset" in values:
        receipt.related_asset = asset
    receipt.full_clean(exclude=("file",))
    receipt.save()
    return receipt


def _hold_file(receipt: Receipt, upload: UploadedFile) -> None:
    receipt.file = upload
    receipt.original_filename = (upload.name or "")[:255]
    receipt.content_type = upload.content_type or ""
    receipt.size_bytes = upload.size or 0


def _uploaded(receipt: Receipt, sha256: str) -> StoredReceiptFile:
    """Record the file's arrival by name, size and digest, and answer the same."""

    told = {"name": receipt.original_filename, "size_bytes": receipt.size_bytes, "sha256": sha256}
    record_event(
        action=AuditLog.Action.UPLOADED,
        obj=receipt,
        type_label="Receipt",
        message=f"Receipt uploaded: {receipt.original_filename}",
        metadata={**told, "content_type": receipt.content_type},
    )
    return told


def file_taken(receipt: Receipt) -> None:
    """Record that the caller opened the file ``receipt`` holds: the one record
    of a receipt's file leaving HQ, under the operation its door bound."""

    record_event(
        action=AuditLog.Action.VIEWED,
        obj=receipt,
        type_label="Receipt",
        message=f"Receipt file viewed: {receipt.original_filename}",
    )


class StoredReceiptFile(TypedDict):
    """The file a receipt holds, as it arrived."""

    name: Annotated[str, Describe("The file's name, as uploaded.")]
    size_bytes: Annotated[int, Describe("The file's size, in bytes.")]
    sha256: Annotated[str, Describe("The file's SHA-256 digest, in hex.")]


@keeps(_KEPT)
@transaction.atomic
def update_receipt(
    command: ReceiptMetadataCommand,
    *,
    principal: Principal,
    current_id: int,
    expected_updated_at: str | None = None,
    sent: frozenset[str] | None = None,
) -> ReceiptSaved:
    receipt = _save(command, current_id=current_id, expected_updated_at=expected_updated_at, sent=sent)
    return {"ok": True, "created": False, "receipt": serialize_receipt(receipt), "message": _said(receipt, "updated")}


@keeps(_REPLACED)
@transaction.atomic
def replace_receipt(
    command: ReceiptUploadCommand,
    *,
    principal: Principal,
    current_id: int,
    expected_updated_at: str | None = None,
    sent: frozenset[str] | None = None,
) -> ReceiptUploaded:
    """The ``receipt.replace`` capability, which authorizes it."""

    del principal
    upload, sha256 = _received(command.file)
    receipt = _save(command, current_id=current_id, expected_updated_at=expected_updated_at, sent=sent, upload=upload)
    return {
        "ok": True,
        "created": False,
        "receipt": serialize_receipt(receipt),
        "file": _uploaded(receipt, sha256),
        "message": _said(receipt, "replaced"),
    }


@transaction.atomic
def upload_receipt(command: ReceiptUploadCommand, *, principal: Principal) -> ReceiptUploaded:
    """The ``receipt.upload`` capability, which authorizes it."""

    del principal
    upload, sha256 = _received(command.file)
    expense, asset = _relations(command)
    receipt = Receipt(
        vendor=command.vendor,
        date=command.date,
        amount=command.amount,
        notes=command.notes,
        related_expense=expense,
        related_asset=asset,
    )
    _hold_file(receipt, upload)
    receipt.full_clean()
    receipt.save()
    return {
        "ok": True,
        "created": True,
        "receipt": serialize_receipt(receipt),
        "file": _uploaded(receipt, sha256),
        "message": _said(receipt, "uploaded"),
    }


def _said(receipt: Receipt, done: str) -> str:
    """What a receipt's write says it did."""

    return ended(f"Receipt “{receipt}” {done}")


def file_cleanup(receipt: Receipt):
    """Delete the private file once the receipt's own delete has committed."""

    name = receipt.file.name if receipt.file else ""
    storage = receipt.file.storage if receipt.file else None
    if not name or storage is None:
        return None
    return lambda: storage.delete(name)


class ReceiptRow(TypedDict):
    """One receipt's metadata; never its file, path or address."""

    id: Annotated[int, Describe("The receipt's id, which its page names it by.")]
    original_filename: Annotated[str, Describe("The file's name as it was uploaded; empty when it had none.")]
    content_type: Annotated[str, Describe(ended(f"The file's media type: {listed(FILE_TYPE_LABELS)}"))]
    size_bytes: Annotated[int, Describe("How big the file is, in bytes.")]
    vendor: Annotated[str, Describe("Who was paid, as the receipt names them; empty when not recorded.")]
    date: Annotated[str | None, Describe("The day on the receipt, an ISO 8601 date; null when not recorded.")]
    amount: Annotated[
        str, Describe("The amount on the receipt, a decimal string with two places.", examples=("12.50",))
    ]
    notes: Notes
    label: Annotated[str, Describe("What the receipt is called wherever it is named: who it is from, else its file.")]
    related_expense: ReceiptExpense
    expense_item: Annotated[str, Describe("What the expense it proves paid for; empty for none.")]
    related_asset: ReceiptAsset
    asset_name: Annotated[str, Describe("The name of the asset it is for; empty for none.")]
    uploaded_at: Annotated[str, Describe("When the file was uploaded, an ISO 8601 date-time.")]
    updated_at: UpdatedAt


class ReceiptRecord(ReceiptRow):
    """One receipt with whether HQ holds its file, and the name and day of the expense it proves."""

    url: PageUrl
    file: Annotated[
        Literal["stored", "missing", "none"],
        Describe(
            "Whether HQ holds its file: `stored`, `missing` when HQ's storage no longer has it, or `none` for no file."
        ),
    ]
    file_type_label: Annotated[str, Describe("The file's type in words; empty for one HQ does not accept.")]
    expense_label: Annotated[str, Describe("What the expense it proves is called; empty for none.")]
    expense_date: Annotated[str | None, Describe("That expense's day, an ISO 8601 date; null for none.")]


class ReceiptSaved(TypedDict):
    """The receipt as saved, and whether the call created it."""

    ok: Literal[True]
    created: Created
    receipt: ReceiptRow
    message: CallMessage


class ReceiptUploaded(ReceiptSaved):
    """The receipt as saved with its file, and whether the call created it."""

    file: StoredReceiptFile
