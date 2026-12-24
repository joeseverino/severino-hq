"""Asset commands and queries shared by web, MCP, and CLI adapters."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, TypedDict

from pydantic import Field

from hq.domains.assets.models import ASSET_CATEGORY_CHOICES, PAYMENT_METHOD_CHOICES, Asset
from hq.platform.application.answer_fields import (
    LinkedContent,
    LinkedDocs,
    LinkedExpenses,
    PageUrl,
    RecordSlug,
    UpdatedAt,
)
from hq.platform.application.answers.page import ResourceCollection
from hq.platform.application.business_use import BusinessUseShare
from hq.platform.application.command_fields import Describe, Names, Refers
from hq.platform.application.entity_links import EntityLink, entity_link
from hq.platform.application.projection import addressable, listing
from hq.platform.application.records.fields import Notes, OneOf, Slug
from hq.platform.application.records.links import newest_expenses, slugs
from hq.platform.application.records.saves import linked_saver, row
from hq.platform.application.references import Kind
from hq.platform.application.sensitivity import safe_doc_ids
lazy from hq.platform.application import zones

# An asset's fields as its command writes them and its row reads them back, each said once.
type AssetName = Annotated[str, Describe(api="Asset name.")]
_CATEGORY = OneOf(ASSET_CATEGORY_CHOICES)
_STATUS = OneOf(Asset.Status.values)
_PAYMENT_METHOD = OneOf(PAYMENT_METHOD_CHOICES, blank=True)
type AssetVendor = Annotated[str, Describe(api="Who it was bought from. Empty when not recorded.")]
type AssetCategory = Annotated[str, _CATEGORY, Describe(api="What type of asset it is.")]
type AssetStatus = Annotated[str, _STATUS, Describe(api="Whether it is in use, or how it left.")]
type PurchaseDate = Annotated[date | None, Describe(api="When it was bought. Null when not recorded.")]
type AssetCost = Annotated[Decimal | None, Describe(api="Total cost. Null when not recorded; zero for a free asset.")]
type AssetCostAmount = Annotated[
    str | None,
    Describe(
        "Total cost, a decimal string with two places.",
        api="Null when not recorded; zero for a free asset.",
        examples=("12.50",),
    ),
]
type AssetDeductible = Annotated[
    str | None,
    Describe(
        "An estimate of what may be deducted: `total_cost` times `business_use_percentage`, "
        "rounded to the cent, as a decimal string.",
        api="Null while its cost is not recorded.",
    ),
]
type SerialNumber = Annotated[str, Describe(api="The maker's serial number. Empty when not recorded.")]
type WarrantyDate = Annotated[date | None, Describe(api="When its warranty ends. Null for none recorded.")]
type AssetProjects = Annotated[
    tuple[str, ...], Names("projects"), Describe(api="Slugs of the projects that use this asset.")
]
type AssetInfrastructure = Annotated[
    str,
    Refers(Asset, "infrastructure"),
    Describe(
        api="The machine, domain or certificate this asset is. A `type:key` reference; empty for none.",
        examples=("machine:lab-1",),
    ),
]
# How an asset or an expense was paid, from the one set both choose from.
type PaymentMethod = Annotated[str, _PAYMENT_METHOD, Describe(api="How it was paid for. Empty when not recorded.")]


def managed_domain(asset: Asset) -> EntityLink | None:
    """The domain HQ manages that a domain asset is, matched by name.

    An asset in the Domain category is named for the domain it registers, so
    its name is the join. None when the name is not a domain HQ knows.
    """

    if asset.category != "domain":
        return None
    name = asset.item_name.strip().lower()
    return entity_link("zone", name) if name in zones.zone_names() else None


@dataclass(frozen=True, slots=True)
class AssetCommand:
    item_name: AssetName
    slug: Slug = ""
    vendor: AssetVendor = ""
    category: AssetCategory = "other"
    purchase_date: PurchaseDate = None
    total_cost: AssetCost = None
    business_use_percentage: BusinessUseShare = 100
    payment_method: PaymentMethod = ""
    serial_number: SerialNumber = ""
    warranty_date: WarrantyDate = None
    status: AssetStatus = Asset.Status.ACTIVE
    notes: Notes = ""
    related_projects: AssetProjects = ()
    infrastructure: Annotated[AssetInfrastructure, Field(title="This is")] = ""


def _row(asset: Asset) -> AssetRow:
    return row(asset, AssetRow, url=entity_link(Kind.ASSET, asset.slug).url)


def serialize_asset(asset: Asset) -> AssetRecord:
    return {
        **_row(asset),
        "relationships": {
            "projects": slugs(asset.related_projects),
            "documentation": safe_doc_ids(asset.documentation_records),
            "content": slugs(asset.content_items),
            "expense_ids": newest_expenses(asset.expenses),
        },
    }


def list_assets(*, limit: int = 50) -> ResourceCollection:
    return listing(Asset, _row, limit=limit)


def get_asset(slug: str) -> AssetRecord:
    return addressable(Asset, serialize_asset, slug)


save_asset = linked_saver("assets", serialize_asset)


class AssetRow(TypedDict):
    """One asset: what it is, what it cost and what it is to the business."""

    slug: RecordSlug
    url: PageUrl
    item_name: AssetName
    vendor: AssetVendor
    category: AssetCategory
    status: AssetStatus
    purchase_date: PurchaseDate
    total_cost: AssetCostAmount
    business_use_percentage: BusinessUseShare
    estimated_deductible_amount: AssetDeductible
    payment_method: PaymentMethod
    serial_number: SerialNumber
    warranty_date: WarrantyDate
    notes: Notes
    infrastructure: AssetInfrastructure
    updated_at: UpdatedAt


class AssetLinks(TypedDict):
    """The records an asset is linked to."""

    projects: Annotated[list[str], Describe("Slugs of the projects that use this asset, sorted.")]
    content: LinkedContent
    documentation: LinkedDocs
    expense_ids: LinkedExpenses


class AssetRecord(AssetRow):
    """One asset with the records it is linked to."""

    relationships: AssetLinks
