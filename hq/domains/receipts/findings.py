"""What Receipts holds that waits on a person: receipts attached to nothing."""

from hq.platform.application.findings.model import FindingRule
from hq.platform.application.findings.steps import Do, Yours
from hq.platform.application.records.findings import Backlog, backlog, named

from .models import Receipt
from .specs import UNLINKED

RULES: tuple[FindingRule, ...] = (
    backlog(
        "receipts-unlinked",
        "Receipts attached to nothing",
        Backlog(
            one="receipt is not attached to an expense or asset",
            many="receipts are not attached to an expense or asset",
            counts="Attached to nothing",
            opens_as="Attach receipts",
            route="receipts:list",
            query={UNLINKED.name: "1"},
            named=lambda: named(Receipt.objects.filter(UNLINKED.keeps).order_by("-uploaded_at")),
        ),
        remedy=Yours(
            Do("Attach each receipt to the expense or asset it proves.", label="Attach each receipt to its record"),
            "Only you know what a receipt was for.",
        ),
        bar="a receipt is attached to nothing",
    ),
)
