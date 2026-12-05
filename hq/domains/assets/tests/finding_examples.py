from collections.abc import Callable
from datetime import date
from decimal import Decimal

from hq.platform.application.tests.finding_examples import Examples, holding

from ..models import Asset

PRICED = {"purchase_date": date(2026, 3, 1), "total_cost": Decimal("120.00")}


def asset(name: str, **fields) -> Callable[[], object]:
    return lambda: Asset.objects.create(item_name=name, **fields)


EXAMPLES = (
    Examples(
        "assets-missing-purchase",
        fires=(
            holding(asset("A router"), asset("A switch", **PRICED), raises=("1 asset has no purchase date or cost",)),
        ),
        # A cost of zero is a free asset, recorded.
        quiet=(holding(asset("A switch", **PRICED), asset("A license", **{**PRICED, "total_cost": Decimal("0.00")})),),
    ),
    Examples(
        "asset-links-to-nothing",
        fires=(
            holding(
                asset("A server", infrastructure="machine:gone"),
                raises=("A server links to machine:gone, which HQ does not have",),
            ),
            # Said by the name it was given, or by the text it holds where that is no reference.
            holding(
                asset("A server", infrastructure="machine:lab-9", infrastructure_name="lab-9"),
                raises=("A server links to lab-9, which HQ does not have",),
            ),
            holding(
                asset("A server", infrastructure="the old rack"),
                raises=("A server links to the old rack, which HQ does not have",),
            ),
        ),
        quiet=(holding(asset("A server")),),
    ),
)
