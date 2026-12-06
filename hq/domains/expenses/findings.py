"""What Expenses holds that waits on a person: expenses with no receipt, and links to nothing."""

from hq.platform.application.findings.model import FindingRule
from hq.platform.application.findings.steps import Do, Yours
from hq.platform.application.records.findings import Backlog, backlog, named
from hq.platform.application.references import links_to_nothing

from .models import Expense
from .specs import NO_RECEIPT

RULES: tuple[FindingRule, ...] = (
    backlog(
        "expenses-without-receipts",
        "Expenses with no receipt",
        Backlog(
            one="expense has no receipt",
            many="expenses have no receipt",
            counts="With no receipt",
            opens_as="Attach receipts",
            route="expenses:list",
            query={NO_RECEIPT.name: "1"},
            named=lambda: named(Expense.objects.filter(NO_RECEIPT.keeps).order_by("-date")),
        ),
        remedy=Yours(
            Do("Upload or attach the receipt for each expense.", label="Attach each receipt"),
            "A receipt is a file only you can hand HQ.",
        ),
        bar="an expense has no receipt, and a deduction needs its receipt",
    ),
    links_to_nothing("expense-links-to-nothing", Expense),
)
