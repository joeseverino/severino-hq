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
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import entity_link
from hq.platform.application.labels import Listed, dotted_html
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.moments import stamp_day
from hq.platform.application.pages import PageAction, PageMixin, RecordPageMixin
from hq.platform.application.problems import problems_about
from hq.platform.application.quoted import Quoted
from hq.platform.application.references import reference_of, referenced_by_row
from hq.platform.application.security import web_principal
from hq.platform.application.status_pill import status_pill
from hq.platform.application.tables import Cell, Fact, Field, facts
from hq.platform.core.writes import RecordDeleteMixin, RecordFormMixin

from .models import ASSET_CATEGORY_CHOICES, PAYMENT_METHOD_CHOICES, Asset

ASSETS_TRAIL = (("Assets", reverse_lazy("assets:list")),)
_CATEGORIES = dict(ASSET_CATEGORY_CHOICES)

VENDOR = Field("Vendor", lambda row: Quoted(row["vendor"]), sort="vendor")
PURCHASED = Field("Purchased", lambda row: stamp_day(row["purchase_date"]), sort="purchase_date", quiet=True)


class AssetListView(ListPageMixin, TemplateView):
    resource = "assets"
    table_empty = "No assets yet."
    template_name = "assets/asset_list.html"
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
        return (PageAction.command("asset.create", primary=True),)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["totals"] = said_totals(self.collection["totals"], narrowed=bool(context["table"]["active_count"]))
        return context


class AssetPage(PageMixin):
    """A page about one asset, or a new one: its trail runs back to the list."""

    model = Asset
    page_trail = ASSETS_TRAIL

    @override
    def trail_label(self, record):
        return record.item_name


class AssetDetailView(RecordPageMixin, TemplateView):
    page_trail = ASSETS_TRAIL
    template_name = "assets/asset_detail.html"
    resource = "assets"
    context_object_name = "asset"
    model = Asset
    stored_related = ("related_projects", "content_items", "documentation_records", "expenses", "receipts")

    @override
    def get_page_title(self):
        return self.record["item_name"]

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        asset = self.stored
        documents = related_documents(asset.documentation_records.all(), listed=asset.related_projects.all())
        principal = web_principal(self.request.user)
        # The page's cut of the queue, which its head's Refresh reads again.
        context["problems"] = problems_about(self.request.path, principal)
        thing = reference_of(asset, "infrastructure", principal=principal)
        costs = asset.total_cost is not None
        context["facts"] = (
            Fact("This is", thing and Listed(thing.kind_label, thing, join="spaced")),
            # A domain asset with no link is matched to the domain of its name.
            Fact("Domain page", None if asset.infrastructure else managed_domain(asset)),
            *facts(self.record, VENDOR, PURCHASED),
            *(facts(self.record, *COSTS) if costs else (Fact("Cost", Cell("Not recorded", muted=True)),)),
            Fact("Payment method", dict(PAYMENT_METHOD_CHOICES).get(asset.payment_method, "")),
            Fact("Serial", Code(asset.serial_number)),
            Fact("Warranty until", asset.warranty_date),
        )
        context["related"] = related.related(
            related.projects(asset.related_projects.all(), documents.projects),
            related.writeups(asset.content_items.all()),
            related.expenses(asset.expenses.all()),
            related.receipts(asset.receipts.all()),
            *documents.groups,
            *referenced_by_row(asset, principal=principal),
        )
        return context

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
            PageAction.command("asset.update", slug),
            PageAction.command("asset.delete", slug),
        )


# What saving the asset's form does, said under it.
FORM_PAGE = {"form_note": "Deductible estimate = cost × business use. Updated when you save."}


class AssetCreateView(AssetPage, RecordFormMixin, CreateView):
    page_title = "New asset"
    extra_context = FORM_PAGE


class AssetUpdateView(AssetPage, RecordFormMixin, UpdateView):
    page_title = "Edit asset"
    extra_context = FORM_PAGE


class AssetDeleteView(AssetPage, RecordDeleteMixin, DeleteView):
    page_title = "Delete asset?"
    template_name = "assets/asset_confirm_delete.html"
    success_url = reverse_lazy("assets:list")
    context_object_name = "asset"
