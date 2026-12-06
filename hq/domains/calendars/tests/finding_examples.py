from datetime import date

from hq.platform.application.tests.finding_examples import Examples, holding

from ..models import Entry

EXAMPLES = (
    Examples(
        "event-links-to-nothing",
        fires=(
            holding(
                lambda: Entry.objects.create(title="Check", starts_on=date(2026, 3, 1), about="asset:gone"),
                raises=("Check links to asset:gone, which HQ does not have",),
            ),
        ),
        quiet=(holding(lambda: Entry.objects.create(title="Check", starts_on=date(2026, 3, 1))),),
    ),
)
