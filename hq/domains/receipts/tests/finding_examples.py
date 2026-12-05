from hq.domains.expenses.tests.finding_examples import attached
from hq.platform.application.tests.finding_examples import Examples, holding

from ..models import Receipt

EXAMPLES = (
    Examples(
        "receipts-unlinked",
        fires=(
            holding(
                lambda: Receipt.objects.create(file="receipts/example.pdf"),
                raises=("1 receipt is not attached to an expense or asset",),
            ),
        ),
        quiet=(holding(attached),),
    ),
)
