from hq.domains.assets.models import Asset
from hq.domains.receipts.models import Receipt
from hq.platform.application.tests.finding_examples import Examples, holding
from hq.platform.application.tests.test_references import an_expense


def attached() -> Receipt:
    """A receipt that proves an expense."""

    return Receipt.objects.create(file="receipts/example.pdf", related_expense=an_expense())


EXAMPLES = (
    Examples(
        "expenses-without-receipts",
        fires=(holding(an_expense, raises=("1 expense has no receipt",)),),
        quiet=(holding(attached),),
    ),
    Examples(
        "expense-links-to-nothing",
        fires=(
            holding(
                lambda: an_expense(about="asset:gone"),
                raises=(
                    (
                        "Example Registrar\xa0· Renewal: Links to asset:gone, which HQ does not have",
                        "Links to asset:gone, which HQ does not have",
                    ),
                ),
            ),
        ),
        quiet=(
            holding(
                lambda: Asset.objects.create(item_name="A router", slug="a-router"),
                lambda: an_expense(about="asset:a-router"),
            ),
        ),
    ),
)
