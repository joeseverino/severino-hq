"""The assets resource, declared on its domain in application/domains.py."""

from decimal import Decimal
from typing import Annotated, TypedDict

from django.db.models import Exists, OuterRef, Q

from hq.domains.assets import services as assets
from hq.domains.assets.services import AssetRow
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses import services as expenses
from hq.platform.application.answer_fields import (
    LinkedContent,
    LinkedDocs,
    LinkedExpenses,
)
from hq.platform.application.describe import Describe
from hq.platform.application.integration_specs import (
    DetailRead,
    ListFilter,
    ListRead,
    ListSort,
    ListToggle,
    ResourceSpec,
)
from hq.platform.application.resources import BoundedQuery, SearchText
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability

from .models import ASSET_CATEGORY_CHOICES, Asset


class AssetQuery(BoundedQuery):
    query: SearchText = None


# Each order the list is read in, the first where none is asked.
SORTS = (
    *ListSort.both("-purchase_date", "Newest purchase", "Oldest purchase"),
    *ListSort.both("item_name", "Name"),
    *ListSort.both("vendor", "Vendor"),
    *ListSort.both("category", "Category"),
    *ListSort.both("total_cost", "Lowest cost", "Highest cost"),
    *ListSort.both("business_use_percentage", "Lowest business use", "Highest business use"),
    *ListSort.both("estimated_deductible_amount", "Lowest deductible", "Highest deductible"),
    *ListSort.both("status", "Status"),
)
FILTERS = (
    ListFilter("status", "Status", Asset.Status.choices),
    ListFilter("category", "Category", ASSET_CATEGORY_CHOICES),
)


def _unpriced() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """An active asset with no date or no cost, kept; a priced one, a free one and a retired one, left out."""

    undated = Asset.objects.create(item_name="Example router", total_cost=Decimal("40.00"))
    uncosted = Asset.objects.create(item_name="Example hub", purchase_date="2030-01-02")
    priced = Asset.objects.create(item_name="Example switch", purchase_date="2030-01-02", total_cost=Decimal("80.00"))
    free = Asset.objects.create(item_name="Example license", purchase_date="2030-01-02", total_cost=Decimal("0.00"))
    retired = Asset.objects.create(item_name="Example modem", status=Asset.Status.RETIRED)
    return (undated.slug, uncosted.slug), (priced.slug, free.slug, retired.slug)


UNPRICED = ListToggle(
    "missing_purchase",
    "No date or cost",
    "True for only the active assets with no purchase date or no cost recorded.",
    Q(status=Asset.Status.ACTIVE) & (Q(purchase_date__isnull=True) | Q(total_cost__isnull=True)),
    _unpriced,
)


def _documented() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """An asset no document names, kept; one a document names, left out."""

    bare = Asset.objects.create(item_name="Example switch")
    named = Asset.objects.create(item_name="Example router")
    DocumentationRecord.objects.create(doc_id="rb-example", title="Example runbook").related_assets.add(named)
    return (bare.slug,), (named.slug,)


NO_DOCS = ListToggle(
    "no_docs",
    "No documents",
    "True for only the assets no document names.",
    Q(~Exists(Asset.documentation_records.through.objects.filter(asset=OuterRef("pk")))),
    _documented,
)


class AssetLinks(TypedDict):
    """The records an asset is linked to."""

    projects: Annotated[list[str], Describe("Slugs of the projects that use this asset, sorted.")]
    content: LinkedContent
    documentation: LinkedDocs
    expense_ids: LinkedExpenses


class AssetRecord(AssetRow):
    """One asset with the records it is linked to."""

    relationships: AssetLinks


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "assets",
            "Assets",
            "Assets and their safe cross-domain relationships.",
            Capability.READ,
            listing=ListRead(
                assets.list_assets,
                AssetQuery,
                AssetRow,
                sorts=SORTS,
                filters=FILTERS,
                toggles=(UNPRICED, NO_DOCS),
                totals=expenses.list_totals,
            ),
            detail=DetailRead(assets.get_asset, AssetRecord, example="usb-microphone"),
            identifier="slug",
            search=SearchDefinition.of(
                Asset,
                "slug",
                ("vendor", "category", "notes"),
                identifiers=("slug", "serial_number"),
                title_field="item_name",
                timestamp_field="purchase_date",
            ),
            web_route="assets:list",
        ),
    )
