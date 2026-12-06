from collections.abc import Callable

from hq.platform.application.tests.finding_examples import AT, Examples, Raised, holding

from ..models import ContentItem


def piece(status: str) -> Callable[[], object]:
    return lambda: ContentItem.objects.create(title=f"A {status} piece", status=status)


EXAMPLES = (
    Examples(
        "content-drafts",
        # Told of by the newest draft, begun as the example's clock reads.
        fires=(
            holding(
                piece("draft"), piece("draft"), raises=(Raised("2 drafts are not published", notice=AT.isoformat()),)
            ),
        ),
        quiet=(holding(piece("published")),),
    ),
    Examples(
        "content-undocumented",
        # A draft is too early to be missing its doc.
        fires=(holding(piece("published"), raises=("1 published piece has no doc linked",)),),
        quiet=(holding(piece("draft")),),
    ),
)
