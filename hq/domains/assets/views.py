from typing import override

from django.urls import reverse_lazy
from django.views.generic import (
    CreateView,
    DeleteView,
    TemplateView,
    UpdateView,
)

from hq.domains.assets.services import managed_domain
from hq.domains.docs_index.services import related_documents
from hq.domains.expenses.services import said_totals
from hq.domains.expenses.views import COSTS
from hq.platform.application import related
from hq.platform.application.action_links import Press
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted_html
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import stamp_day
from hq.platform.application.page_body import Section, Words
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.references import reference_of, referenced_by_row
from hq.platform.application.security import web_principal
from hq.platform.application.service_context import record_changes
from hq.platform.application.status_pill import status_pill
from hq.platform.application.tables import Cell, Fact, Field, facts
from hq.platform.core.writes import RecordDeleteMixin, RecordFormMixin, deletes

from .models import ASSET_CATEGORY_CHOICES, PAYMENT_METHOD_CHOICES, Asset

ASSETS_TRAIL = (("Assets", reverse_lazy("assets:list")),)
_CATEGORIES = dict(ASSET_CATEGORY_CHOICES)

VENDOR = Field("Vendor", lambda row: Quoted(row["vendor"]), sort="vendor")
PURCHASED = Field("Purchased", lambda row: stamp_day(row["purchase_date"]), sort="purchase_date", quiet=True)


class AssetListView(ListPageMixin, TemplateView):
    resource = "assets"
    table_empty = "No assets yet."
    page_title = "Assets"
    table_selectable = True
    table_columns = (
        Field(
            "Item",
            sort="item_name",
            value=lambda row: Cell.of(entity_link("asset", row["slug"], label=row["item_name"])),
        ),
        VENDOR,
        Field("Category", sort="category", value=lambda row: Cell(_CATEGORIES[row["category"]])),
        PURCHASED,
        *COSTS,
        Field("Status", sort="status", value=lambda row: Cell.state(Asset.Status(row["status"]))),
    )
    table_search_placeholder = "Search assets, vendors, serials, and notes…"

    @override
    def get_page_actions(self):
        return (PageAction.of(Press("asset.create"), primary=True),)

    @override
    def body(self):
        return (said_totals(self.collection["totals"], narrowed=self.narrowed),)


class AssetPage(PageMixin):
    """A page about one asset, or a new one: its trail runs back to the list."""

    model = Asset
    page_trail = ASSETS_TRAIL

    @override
    def trail_label(self, record):
        return record.item_name


class AssetDetailView(RecordPageMixin, TemplateView):
    page_trail = ASSETS_TRAIL
    resource = "assets"
    model = Asset
    stored_related = ("related_projects", "content_items", "documentation_records", "expenses", "receipts")

    @override
    def get_page_title(self):
        return self.record["item_name"]

    @override
    def body(self):
        asset = self.stored
        documents = related_documents(asset.documentation_records.all(), listed=asset.related_projects.all())
        principal = web_principal(self.request.user)
        thing = reference_of(asset, "infrastructure", principal=principal)
        costs = asset.total_cost is not None
        said = (
            Fact("This is", thing and Listed(thing.kind_label, thing, join="spaced")),
            # A domain asset with no link is matched to the domain of its name.
            Fact("Domain page", None if asset.infrastructure else managed_domain(asset)),
            *facts(self.record, VENDOR, PURCHASED),
            *(facts(self.record, *COSTS) if costs else (Fact("Cost", Cell("Not recorded", muted=True)),)),
            Fact("Payment method", dict(PAYMENT_METHOD_CHOICES).get(asset.payment_method, "")),
            Fact("Serial", Code(asset.serial_number)),
            Fact("Warranty until", asset.warranty_date),
        )
        return (
            Section("Asset", said),
            Section("Notes", Words(asset.notes)),
            *related.related(
                related.projects(asset.related_projects.all(), documents.projects),
                related.writeups(asset.content_items.all()),
                related.expenses(asset.expenses.all()),
                related.receipts(asset.receipts.all()),
                *documents.groups,
                *referenced_by_row(asset, principal=principal),
            ),
            record_changes(asset, principal),
        )

    @override
    def get_page_lede(self):
        return dotted_html(
            dict(ASSET_CATEGORY_CHOICES)[self.record["category"]],
            status_pill(Asset.Status(self.record["status"])),
        )

    @override
    def get_page_actions(self):
        slug = self.record["slug"]
        return (
            PageAction.of(Press("asset.update", slug)),
            PageAction.of(Press("asset.delete", slug)),
        )


# What saving the asset's form does, said under it.
SAVING = "Deductible estimate = cost × business use. Updated when you save."


class AssetCreateView(AssetPage, RecordFormMixin, CreateView):
    page_title = "New asset"
    form_note = SAVING


class AssetUpdateView(AssetPage, RecordFormMixin, UpdateView):
    page_title = "Edit asset"
    form_note = SAVING


class AssetDeleteView(AssetPage, RecordDeleteMixin, DeleteView):
    page_title = "Delete asset?"
    success_url = reverse_lazy("assets:list")

    @override
    def consequences(self):
        return deletes(self.object.item_name, "permanently. Its expenses and receipts stay, unlinked.")
