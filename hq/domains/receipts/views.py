"""Receipt views.

Receipt files are stored OUTSIDE the app and are never exposed via the public
media URL. The ``ReceiptFileView`` streams the file only to authenticated users.
"""

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import override

from django.db.models import Count
from django.http import FileResponse, Http404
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
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted, dotted_html, human_bytes
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import moment, stamp_day, when
from hq.platform.application.money import money
from hq.platform.application.pages import PageAction, PageMixin, RecordPageMixin
from hq.platform.application.printable import format_html
from hq.platform.application.routes import reverse
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Row, facts
from hq.platform.application.url_query import with_query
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
    template_name = "list_page.html"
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
        return (PageAction.command(UPLOAD, primary=True),)


class ReceiptPage(PageMixin):
    """A page about one receipt, or a new one: its trail runs back to the list."""

    page_trail = RECEIPTS_TRAIL

    @override
    def trail_label(self, record):
        return str(record)


class ReceiptDetailView(RecordPageMixin, TemplateView):
    resource = "receipts"
    context_object_name = "receipt"
    url_kwarg = "pk"
    template_name = "receipts/receipt_detail.html"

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
            actions.append(PageAction.command(UPDATE, pk, variant="expense", primary=True))
        stored = record["file"] == "stored"
        actions += [
            *([PageAction("Download file", reverse("receipts:file", args=[pk]))] if stored else []),
            PageAction.command("receipt.update", pk),
            PageAction.command("receipt.delete", pk),
        ]
        return tuple(actions)

    @override
    def get_context_data(self, **kwargs):
        record = self.record
        size = record["size_bytes"]
        file_picture = record["file"] == "stored" and served_type(record["content_type"]) in PICTURE_CONTENT_TYPES
        file_line = str(dotted(record["file_type_label"], human_bytes(size) if size else "")) or "Open"
        expense, asset = record["related_expense"], record["related_asset"]
        return super().get_context_data(
            **kwargs,
            file_picture=file_picture,
            file_line=file_line,
            facts=(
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
                Fact(
                    "File",
                    None
                    if file_picture or record["file"] != "stored"
                    else Cell(file_line, data={"receipt-file": "link"}),
                    url=reverse("receipts:file", args=[record["id"]]),
                ),
            ),
        )


_MATCH_COLUMNS = (
    Field("Date", kind="status"),
    Field("Vendor"),
    Field("Item"),
    Field("Cost", kind="numeric", drop=2),
)


class ReceiptMatchView(ReceiptPage, TemplateView):
    """Suggest potential Expense links for an unlinked receipt."""

    template_name = "receipts/receipt_match.html"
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
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        receipt = ctx["receipt"] = self.receipt
        ctx["facts"] = (
            Fact("Vendor", receipt.vendor),
            Fact("Date", receipt.date),
            Fact("Amount", receipt.amount),
            Fact("Original file", receipt.original_filename),
        )

        # Only suggest if it's currently unlinked.
        if receipt.related_expense or receipt.related_asset:
            ctx["already_linked"] = True
            return ctx

        # With no match, a new expense starts from what the receipt says.
        ctx["new_expense"] = with_query(reverse("expenses:create"), {"vendor": receipt.vendor, "cost": receipt.amount})
        # Find potential expenses with the same vendor or same amount.
        potential_expenses = Expense.objects.annotate(receipt_count=Count("receipts")).filter(receipt_count=0)

        # Refine matches: same amount is a strong signal, same vendor is a decent signal.
        matches = []
        if receipt.amount > 0:
            matches = list(potential_expenses.filter(total_cost=receipt.amount))

        if not matches and receipt.vendor:
            matches = list(potential_expenses.filter(vendor__icontains=receipt.vendor))

        # Each match with its one control, which links it to this receipt.
        ctx["matches"] = DataTable(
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
                                PageAction.post(
                                    UPDATE,
                                    receipt.pk,
                                    sends={"related_expense": str(expense.pk)},
                                    variant="link",
                                    primary=True,
                                ),
                            ),
                        )
                    ),
                )
                for expense in matches[:10]
            ),
        )
        return ctx


class ReceiptLinkView(CommandPress):
    """Link a receipt to the expense it paid for; the update keeps the rest."""

    submits = UPDATE
    runs = ((UPDATE, "link"),)
    target_argument = "pk"
    success_url_name = "receipts:detail"

    def went_to(self, answer):
        return reverse("receipts:detail", kwargs=self.kwargs)


# The fields its form page draws beyond the form's own loop.
FORM_PAGE = {"form_fields": "receipts/_receipt_fields.html"}


class ReceiptFormPage(CommandFormPage, ReceiptPage, CapabilityFormMixin):
    """A receipt's form, said as the upload command's page says it: a new file
    is the upload's or the replace capability's, details alone the record's update."""

    creates = UPLOAD
    updates = UPDATE
    listed_route = "receipts:list"
    extra_context = FORM_PAGE
    model = Receipt
    result_key = "receipt"
    identity_attr = "pk"
    identity_result_key = "id"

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
    template_name = "receipts/receipt_confirm_delete.html"
    success_url = reverse_lazy("receipts:list")
    context_object_name = "receipt"


def _file_response(receipt: Receipt, path: Path, content_type: str, *, inline: bool) -> FileResponse:
    response = FileResponse(
        path.open("rb"),
        content_type=content_type,
        as_attachment=not inline,
        filename=receipt.original_filename or path.name,
    )
    response["X-Content-Type-Options"] = "nosniff"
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
