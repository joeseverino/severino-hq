"""What Assets holds that waits on a person: assets with no purchase date or cost, and links to nothing."""

from dataclasses import replace

from hq.platform.application.entity_links import EntityLink, entity_link
from hq.platform.application.findings.model import FindingRule
from hq.platform.application.findings.steps import Do, Yours
from hq.platform.application.records.findings import Backlog, backlog
from hq.platform.application.references import links_to_nothing

from .models import Asset
from .specs import UNPRICED


def _unpriced() -> tuple[EntityLink, ...]:
    """Each active asset with no purchase date or no cost, by name, with which it lacks."""

    found = Asset.objects.filter(UNPRICED.keeps).order_by("item_name")
    return tuple(
        replace(
            entity_link("asset", asset.slug, label=asset.item_name),
            detail=_lacks(asset.purchase_date is None, asset.total_cost is None),
        )
        for asset in found.only("item_name", "slug", "purchase_date", "total_cost")
    )


def _lacks(date: bool, cost: bool) -> str:
    return {(True, True): "no purchase date or cost", (True, False): "no purchase date"}.get((date, cost), "no cost")


RULES: tuple[FindingRule, ...] = (
    backlog(
        "assets-missing-purchase",
        "Assets with no purchase date or cost",
        Backlog(
            one="asset has no purchase date or cost",
            many="assets have no purchase date or cost",
            counts="With no purchase date or cost",
            opens_as="Fill in details",
            route="assets:list",
            query={UNPRICED.name: "1"},
            named=_unpriced,
        ),
        remedy=Yours(
            Do("Fill in each asset's purchase date and cost.", label="Fill purchase dates"),
            "Only you have the receipt that says them.",
        ),
        bar="an active asset lacks the purchase date or cost depreciation needs",
    ),
    links_to_nothing("asset-links-to-nothing", Asset),
)
