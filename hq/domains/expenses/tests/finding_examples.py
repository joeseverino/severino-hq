from hq.domains.assets.models import Asset
from hq.domains.receipts.models import Receipt
from hq.platform.application.tests.finding_examples import Examples, holding
from hq.platform.application.tests.test_references import an_expense

MARKUP = 'A tag title="example"'


def attached() -> Receipt:
    """A receipt that proves an expense."""

    return Receipt.objects.create(file="receipts/example.pdf", related_expense=an_expense())


EXAMPLES = (
    Examples(
        "expenses-without-receipts",
        fires=(
            holding(an_expense, raises=("1 expense has no receipt",)),
            # A person's text is never read as a machine's, however it is written.
            holding(lambda: an_expense(item=MARKUP), raises=("1 expense has no receipt",)),
        ),
        quiet=(holding(attached),),
    ),
    Examples(
        "expense-links-to-nothing",
        fires=(
            *(
                holding(
                    lambda item=item: an_expense(item=item, about="asset:gone"),
                    raises=(
                        (
                            f"Example Registrar\xa0· {item}: Links to asset:gone, which HQ does not have",
                            "Links to asset:gone, which HQ does not have",
                        ),
                    ),
                )
                for item in ("Renewal", MARKUP)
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
