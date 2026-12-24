"""Receipt views.

Receipt files are stored OUTSIDE the app and are never exposed via the public
media URL. The ``ReceiptFileView`` streams the file only to authenticated users.
"""

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import override

from django.db.models import Count
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBase
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import (
    CreateView,
    DeleteView,
    TemplateView,
    UpdateView,
    View,
)

from hq.domains.expenses.models import Expense
from hq.domains.receipts.services import (
    REPLACE,
    UPDATE,
    UPLOAD,
    file_taken,
    served_type,
    stored_file,
)
from hq.platform.application.absence import NoneHeld, Unreadable
from hq.platform.application.action_links import Press
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted, dotted_html, human_bytes
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import moment, stamp_day, when
from hq.platform.application.money import money
from hq.platform.application.page_body import Empty, Notice, Section, Words
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.printable import format_html
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Piece, Row, facts
from hq.platform.core.demo_mode import showing_demo
from hq.platform.core.writes import CapabilityFormMixin, CommandFormPage, CommandPress, RecordDeleteMixin

from .models import Receipt
from .validation import (
    INLINE_SAFE_CONTENT_TYPES,
    PICTURE_CONTENT_TYPES,
)

RECEIPTS_TRAIL = (("Receipts", reverse_lazy("receipts:list")),)


def _paid_for(row) -> tuple[Cell, ...]:
    """What the receipt is for: its expense, its asset, or both."""

    found = []
    if row["related_expense"]:
        found.append(Cell.of(entity_link("expense", row["related_expense"], label=row["expense_item"])))
    if row["related_asset"]:
        found.append(Cell.of(entity_link("asset", row["related_asset"], label=row["asset_name"])))
    return tuple(found)


# When and how much it says was paid.
PAID = (
    Field("Date", lambda row: stamp_day(row["date"]), sort="date"),
    Field("Amount", lambda row: Cell(amount=row["amount"]), sort="amount", css="key-col", kind="numeric"),
)


class ReceiptListView(ListPageMixin, TemplateView):
    resource = "receipts"
    table_empty = "No receipts yet."
    page_title = "Receipts"
    table_selectable = True
    table_columns = (
        Field(
            "Vendor",
            sort="vendor",
            value=lambda row: Cell.of(entity_link("receipt", row["id"], label=row["label"])),
        ),
        *PAID,
        Field("For", value=lambda row: Cell(lines=_paid_for(row))),
        Field("File", sort="original_filename", value=lambda row: Cell(row["original_filename"] or "", muted=True)),
        Field(
            "Uploaded",
            sort="uploaded_at",
            kind="status",
            value=lambda row: Cell(moment=moment(row["uploaded_at"]), muted=True),
        ),
    )
    table_search_placeholder = "Search vendors, filenames, and notes…"

    @override
    def get_page_actions(self):
        return (PageAction.of(Press(UPLOAD), primary=True),)


class ReceiptPage(PageMixin):
    """A page about one receipt, or a new one: its trail runs back to the list."""

    page_trail = RECEIPTS_TRAIL

    @override
    def trail_label(self, record):
        return str(record)


class ReceiptDetailView(RecordPageMixin, TemplateView):
    resource = "receipts"
    url_kwarg = "pk"

    @override
    def get_page_title(self):
        return self.record["label"]

    @override
    def get_page_lede(self):
        record = self.record
        return str(dotted(record["original_filename"], f"uploaded {when(moment(record['uploaded_at']))}"))

    @override
    def get_page_actions(self):
        record = self.record
        pk = record["id"]
        actions = []
        if not record["related_expense"] and not record["related_asset"]:
            actions.append(PageAction.of(Press(UPDATE, str(pk), variant="expense"), primary=True))
        stored = record["file"] == "stored"
        actions += [
            *([PageAction("Download file", reverse("receipts:file", args=[pk]))] if stored else []),
            PageAction.of(Press("receipt.update", str(pk))),
            PageAction.of(Press("receipt.delete", str(pk))),
        ]
        return tuple(actions)

    @override
    def body(self):
        record = self.record
        pk, stored, named = record["id"], record["file"] == "stored", record["original_filename"]
        pictured = stored and served_type(record["content_type"]) in PICTURE_CONTENT_TYPES
        size = record["size_bytes"]
        file_line = str(dotted(record["file_type_label"], human_bytes(size) if size else "")) or "Open"
        expense, asset = record["related_expense"], record["related_asset"]
        said = (
            *facts(record, *PAID),
            Fact(
                "Expense",
                expense
                and Listed(
                    entity_link("expense", expense, label=record["expense_label"]),
                    Cell(moment=stamp_day(record["expense_date"]), form="day", muted=True),
                    join="spaced",
                ),
            ),
            Fact("Asset", asset and entity_link("asset", asset, label=record["asset_name"])),
            # Its name is the lede's, so a file that is no picture is its type and size, linked: the head's
            # download can wait in its menu on a phone, behind the action that files the receipt.
            Fact("File", file_line if stored and not pictured else None, url=reverse("receipts:file", args=[pk])),
        )
        if pictured:
            alt = f"The receipt, {named or 'as uploaded'}"
            shown: Piece | Cell = Piece(
                Partial.DOCUMENT_PICTURE, {"src": reverse("receipts:picture", args=[pk]), "alt": alt}, alt
            )
        elif stored:
            shown = Cell()
        else:
            lost = record["file"] == "missing"
            held = Unreadable("missing from storage") if lost else NoneHeld("file")
            filled = Cell("Replace the file" if lost else "Add a file", reverse("receipts:edit", args=[pk]))
            shown = Cell(held, parts=Listed(filled))
        return (
            Section("Receipt", said),
            Section("Notes", Words(record["notes"])),
            Section("File", shown, aside=file_line if pictured else None),
        )


_MATCH_COLUMNS = (
    Field("Date", kind="status"),
    Field("Vendor"),
    Field("Item"),
    Field("Cost", kind="numeric", drop=2),
)


class ReceiptMatchView(ReceiptPage, TemplateView):
    """Suggest potential Expense links for an unlinked receipt."""

    page_title = "Link receipt"

    @cached_property
    def receipt(self):
        return get_object_or_404(Receipt, pk=self.kwargs["pk"])

    @override
    def get(self, request, *args, **kwargs):
        # The page's trail reads the record the way a detail view holds it.
        self.object = self.receipt
        return super().get(request, *args, **kwargs)

    @override
    def get_page_lede(self):
        receipt = self.receipt
        return dotted_html(
            format_html("<strong>{}</strong>", receipt.vendor or "(Unknown vendor)"), money(receipt.amount)
        )

    @override
    def get_page_actions(self):
        return (PageAction("Cancel", self.receipt.get_absolute_url()),)

    @override
    def body(self):
        receipt, expense, asset = self.receipt, self.receipt.related_expense, self.receipt.related_asset
        facts = Section(
            "Receipt",
            (
                Fact("Vendor", Quoted(receipt.vendor)),
                Fact("Date", receipt.date),
                Fact("Amount", receipt.amount),
                Fact("Original file", Quoted(receipt.original_filename)),
            ),
        )
        # Only suggest if it's currently unlinked.
        if expense or asset:
            linked = dotted(
                entity_link("expense", str(expense.pk), label=expense.label) if expense else None,
                entity_link("asset", asset.slug, label=asset.item_name) if asset else None,
            )
            return (Notice("Already linked to", linked, tone="info"), facts)
        # With no match, a new expense starts from what the receipt says.
        starts = {"vendor": receipt.vendor, "cost": str(receipt.amount)}
        return (
            facts,
            Section(
                "Matching expenses",
                self.matches or Empty("None match.", remedy=PageAction.of(Press("expense.create", given=starts))),
                lede="Expenses without a receipt that match this vendor or amount.",
            ),
        )

    @property
    def matches(self) -> DataTable | None:
        """The expenses this receipt may be for, each with its one control, which links it."""

        receipt = self.receipt
        # Find potential expenses with the same vendor or same amount.
        potential_expenses = Expense.objects.annotate(receipt_count=Count("receipts")).filter(receipt_count=0)

        # Refine matches: same amount is a strong signal, same vendor is a decent signal.
        matches = []
        if receipt.amount > 0:
            matches = list(potential_expenses.filter(total_cost=receipt.amount))

        if not matches and receipt.vendor:
            matches = list(potential_expenses.filter(vendor__icontains=receipt.vendor))

        if not matches:
            return None
        return DataTable(
            "Matching expenses",
            _MATCH_COLUMNS,
            tuple(
                Row(
                    (
                        Cell(moment=expense.date),
                        Cell(expense.vendor, name=True),
                        Cell(expense.item),
                        Cell(amount=expense.total_cost),
                    ),
                    actions=tuple(
                        filter(
                            None,
                            (
                                PageAction.of(
                                    Press(
                                        UPDATE,
                                        str(receipt.pk),
                                        sends={"related_expense": str(expense.pk)},
                                        variant="link",
                                    ),
                                    primary=True,
                                ),
                            ),
                        )
                    ),
                )
                for expense in matches[:10]
            ),
        )


class ReceiptLinkView(CommandPress):
    """Link a receipt to the expense it paid for; the update keeps the rest."""

    submits = UPDATE
    runs = ((UPDATE, "link"),)
    target_argument = "pk"
    success_url_name = "receipts:detail"

    def went_to(self, answer):
        return reverse("receipts:detail", kwargs=self.kwargs)


class ReceiptFormPage(CommandFormPage, ReceiptPage, CapabilityFormMixin):
    """A receipt's form, said as the upload command's page says it: a new file
    is the upload's or the replace capability's, details alone the record's update."""

    creates = UPLOAD
    updates = UPDATE
    listed_route = "receipts:list"
    # The file first: the rest is read off it.
    field_order = ("file", "vendor", "date", "amount", "notes", "related_expense", "related_asset")
    model = Receipt

    @override
    def capability(self, form):
        if not self.adding and form.cleaned_data.get("file") is not None:
            return REPLACE
        return super().capability(form)


class ReceiptCreateView(ReceiptFormPage, CreateView):
    page_title = "New receipt"

    @override
    def get_initial(self):
        """Opened from an expense's page, the form starts on that expense."""

        initial = super().get_initial()
        asked = self.request.GET.get("related_expense", "")
        if asked.isdigit():
            initial["related_expense"] = int(asked)
        return initial


class ReceiptUpdateView(ReceiptFormPage, UpdateView):
    page_title = "Edit receipt"

    @override
    def get_initial(self):
        """The file it holds, named and linked as HQ serves it: its storage is never served."""

        initial = super().get_initial()
        if self.object.file:
            initial["file"] = _StoredFile(
                self.object.original_filename or Path(self.object.file.name).name,
                reverse("receipts:file", args=[self.object.pk]),
            )
        return initial


@dataclass(frozen=True, slots=True)
class _StoredFile:
    """A receipt's file as its form's control names and links it."""

    name: str
    url: str

    def __str__(self) -> str:
        return self.name


class ReceiptDeleteView(ReceiptPage, RecordDeleteMixin, DeleteView):
    page_title = "Delete receipt?"
    model = Receipt
    success_url = reverse_lazy("receipts:list")

    @override
    def consequences(self):
        return (Cell("Deletes this receipt and its file permanently."),)


# What a demo shows in place of a receipt's file: a blank page.
_BLANK = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 400"><path fill="#e7e5e4" d="M0 0h300v400H0z"/></svg>'
)


def _file_response(receipt: Receipt, path: Path, content_type: str, *, inline: bool) -> HttpResponseBase:
    if showing_demo():
        return HttpResponse(_BLANK, content_type="image/svg+xml")
    response = FileResponse(
        path.open("rb"),
        content_type=content_type,
        as_attachment=not inline,
        filename=receipt.original_filename or path.name,
    )
    response["Cache-Control"] = "private, no-store"
    return response


class ReceiptFileView(View):
    """Auth-protected download of a receipt's underlying file."""

    def get(self, _request, pk: int):
        receipt = get_object_or_404(Receipt, pk=pk)
        if (path := stored_file(receipt)) is None:
            raise Http404("This receipt has no file HQ can open.")

        file_taken(receipt)

        content_type = served_type(receipt.content_type)
        # Rendered in place only for the formats meant to be looked at.
        # Downloading the rest costs a click and removes the question of what
        # a browser might decide to do with it.
        return _file_response(receipt, path, content_type, inline=content_type in INLINE_SAFE_CONTENT_TYPES)


class ReceiptPictureView(View):
    """The picture a receipt's page draws of it, for a file that is an image
    an <img> shows; anything else is not found here.

    Not audited: the browser asks for it on every view of the page, which is
    the read, and HQ records no read of a record's page. Taking the file away
    is the download, which is recorded.
    """

    def get(self, _request, pk: int):
        receipt = get_object_or_404(Receipt, pk=pk)
        content_type = served_type(receipt.content_type)
        if content_type not in PICTURE_CONTENT_TYPES or (path := stored_file(receipt)) is None:
            raise Http404("This receipt has no picture to show.")
        return _file_response(receipt, path, content_type, inline=True)
