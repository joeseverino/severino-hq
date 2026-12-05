"""Asset commands and queries shared by web, MCP, and CLI adapters."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import partial
from typing import Annotated, Any, TypedDict

from pydantic import Field

from hq.domains.assets.models import ASSET_CATEGORY_CHOICES, PAYMENT_METHOD_CHOICES, Asset
from hq.platform.application.answer_fields import PageUrl, RecordSlug, UpdatedAt
from hq.platform.application.business_use import BusinessUseShare
from hq.platform.application.command_fields import Describe, Names, Refers
from hq.platform.application.entity_links import EntityLink, entity_link
from hq.platform.application.projection import addressable, listing
from hq.platform.application.records.fields import Notes, Slug, one_of
from hq.platform.application.records.links import linked
from hq.platform.application.records.saves import Held, Link, linked_saver, row
from hq.platform.application.references import Kind
lazy from hq.platform.application import zones

# An asset's fields as its command writes them and its row reads them back, each said once.
type AssetName = Annotated[str, Describe(api="What the asset is called.")]
_CATEGORY = one_of(ASSET_CATEGORY_CHOICES)
_STATUS = one_of(Asset.Status.values)
_PAYMENT_METHOD = one_of(PAYMENT_METHOD_CHOICES, blank=True)
type AssetVendor = Annotated[str, Describe(api="Who it was bought from. Empty when not recorded.")]
type AssetCategory = Annotated[_CATEGORY, Describe(api="What type of asset it is.")]
type AssetStatus = Annotated[_STATUS, Describe("Whether it is in use, or how it left.")]
type PurchaseDate = Annotated[date | None, Describe(api="When it was bought. Null when not recorded.")]
type AssetCost = Annotated[
    Decimal | None, Describe(api="What it cost in all. Null when not recorded; zero for a free asset.")
]
type AssetCostAmount = Annotated[
    str | None,
    Describe(
        "What it cost in all, a decimal string with two places.",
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
type WarrantyDate = Annotated[date | None, Describe("When its warranty ends.", api="Null for none recorded.")]
type AssetProjects = Annotated[
    tuple[str, ...], Names("projects"), Describe(api="The slugs of the projects this asset serves.")
]
type AssetInfrastructure = Annotated[
    str,
    Refers(Asset, "infrastructure"),
    Describe(
        "The machine, domain or certificate this asset is.",
        api="A `type:key` reference; empty for none.",
        examples=("machine:lab-1",),
    ),
]
# How an asset or an expense was paid, from the one set both choose from.
type PaymentMethod = Annotated[_PAYMENT_METHOD, Describe(api="How it was paid for. Empty when not recorded.")]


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


def serialize_asset(asset: Asset, *, relationships: bool = False) -> dict[str, Any]:
    return linked(
        row(asset, AssetRow, url=entity_link(Kind.ASSET, asset.slug).url),
        asset,
        relationships=relationships,
        projects=asset.related_projects,
    )


def list_assets(*, limit: int = 50) -> dict[str, Any]:
    return listing(Asset, serialize_asset, limit=limit)


def get_asset(slug: str) -> dict[str, Any]:
    return addressable(Asset, serialize_asset, slug)


save_asset = linked_saver(
    "assets",
    partial(serialize_asset, relationships=True),
    refusals=Held("That asset was not found.", "That asset changed after it was read."),
    links={"related_projects": Link("slug", "A related project was not found.")},
)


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
