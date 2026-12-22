from typing import override

from django.urls import reverse_lazy
from django.views.generic import (
    CreateView,
    DeleteView,
    FormView,
    TemplateView,
    UpdateView,
)

from hq.domains.docs_index.services import SYNC
from hq.platform.application import related
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import dotted_html
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import stamp_day
from hq.platform.application.pages import PageAction, PageMixin, RecordPageMixin
from hq.platform.application.printable import format_html
from hq.platform.application.quoted import Quoted
from hq.platform.application.status_pill import status_pill
from hq.platform.application.tables import Cell, Fact, Field
from hq.platform.application.web_addresses import web_url
from hq.platform.core.writes import CapabilityCommandMixin, RecordDeleteMixin, RecordFormMixin

from .forms import ManifestImportForm
from .models import DocStatus, DocumentationRecord

DOCS_TRAIL = (("Docs", reverse_lazy("docs_index:list")),)

LAST_CHANGED = Field("Last changed", lambda row: stamp_day(row["last_reviewed"]), sort="last_reviewed", quiet=True)


class DocsListView(ListPageMixin, TemplateView):
    resource = "documentation"
    table_empty = "No documents yet."
    template_name = "list_page.html"
    page_title = "Docs"
    table_selectable = True
    # The ID sits beside a title of a dozen words, which it leaves the room.
    table_columns = (
        Field(
            "Title",
            sort="title",
            css="key-col",
            value=lambda row: Cell.of(entity_link("document", row["doc_id"], label=row["title"])),
        ),
        Field("ID", sort="doc_id", value=lambda row: Cell(row["doc_id"], readout=True)),
        Field("Type", sort="doc_type", value=lambda row: Cell(row["doc_type_label"])),
        Field("Environment", sort="environment", value=lambda row: Cell(row["environment_label"])),
        Field("Status", sort="status", value=lambda row: Cell.state(row["state"])),
        Field("Sensitivity", sort="sensitivity", value=lambda row: Cell.chip(row["sensitivity_label"])),
        LAST_CHANGED,
    )
    table_search_placeholder = "Search IDs, titles, systems, paths, and notes…"

    @override
    def get_page_actions(self):
        return (
            PageAction.command(SYNC),
            PageAction.command("documentation.create", primary=True),
        )

    @override
    def row(self, item):
        record = DocumentationRecord
        return {
            **item,
            "state": record.Status(item["status"]),
            "doc_type_label": record.DocType(item["doc_type"]).label,
            "environment_label": record.Environment(item["environment"]).label,
            "sensitivity_label": record.Sensitivity(item["sensitivity"]).label,
        }


class DocsPage(PageMixin):
    """A page about one doc record, or a new one: its trail runs back to the list."""

    model = DocumentationRecord
    page_trail = DOCS_TRAIL

    @override
    def trail_label(self, record):
        return record.doc_id


class DocsDetailView(RecordPageMixin, TemplateView):
    resource = "documentation"
    context_object_name = "record"
    page_trail = DOCS_TRAIL
    template_name = "docs_index/docs_detail.html"
    model = DocumentationRecord
    stored_related = ("related_projects", "related_assets", "related_expenses", "content_items")

    @override
    def get_context_data(self, **kwargs):
        found, record = self.stored, self.record
        return super().get_context_data(**kwargs) | {
            "facts": (
                Fact("System / service", Quoted(record["system"])),
                Fact("Obsidian path", Code(record["obsidian_path"])),
                Fact("GitHub path", Code(record["github_path"])),
                Fact("External URL", Quoted(record["external_url"]), url=web_url(record["external_url"])),
                LAST_CHANGED.fact(record),
                Fact("Safe for AI export", "Yes" if found.is_safe_for_ai_export else Cell("No", name=True)),
            ),
            "related": related.related(
                related.projects(found.related_projects.all()),
                related.assets(found.related_assets.all()),
                related.expenses(found.related_expenses.all()),
                related.writeups(found.content_items.all()),
            ),
        }

    @override
    def get_page_title(self):
        return self.record["title"]

    @override
    def get_page_lede(self):
        record = self.record
        return dotted_html(
            format_html("<code>{}</code>", record["doc_id"]),
            format_html(
                "{} {} {}",
                dotted_html(
                    DocumentationRecord.DocType(record["doc_type"]).label,
                    DocumentationRecord.Environment(record["environment"]).label,
                ),
                status_pill(DocStatus(record["status"])),
                status_pill(DocumentationRecord.Sensitivity(record["sensitivity"]).label, chip=True),
            ),
        )

    @override
    def get_page_actions(self):
        doc_id = self.record["doc_id"]
        return (
            PageAction.command("documentation.update", doc_id),
            PageAction.command("documentation.delete", doc_id),
        )


class DocsCreateView(DocsPage, RecordFormMixin, CreateView):
    page_title = "New document"


class DocsUpdateView(DocsPage, RecordFormMixin, UpdateView):
    page_title = "Edit document"
    slug_field = "doc_id"
    slug_url_kwarg = "doc_id"


class DocsDeleteView(DocsPage, RecordDeleteMixin, DeleteView):
    page_title = "Delete document?"
    template_name = "docs_index/docs_confirm_delete.html"
    slug_field = "doc_id"
    slug_url_kwarg = "doc_id"
    success_url = reverse_lazy("docs_index:list")
    context_object_name = "record"


class ManifestImportView(DocsPage, CapabilityCommandMixin, FormView):
    """A vault's manifest file imported through the sync every door runs."""

    template_name = "docs_index/import.html"
    form_class = ManifestImportForm
    submits = SYNC
    success_url_name = "docs_index:list"
    page_title = "Import documentation manifest"
    page_lede = "Upload a JSON list with one entry per vault document."

    def payload(self, form):
        return {"manifest": form.cleaned_data["manifest_file"], "update_existing": form.cleaned_data["update_existing"]}
