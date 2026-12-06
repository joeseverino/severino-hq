from collections.abc import Callable
from unittest import mock

from hq.platform.application.tests.finding_examples import Examples, holding


def unread(count: int) -> Callable[[], object]:
    """The contact form's store, as its last read left it."""

    return lambda: mock.patch("hq.domains.contacts.inbox.unread", return_value=(count, "ok"))


EXAMPLES = (
    Examples(
        "contacts-unread",
        fires=(holding(unread(2), raises=("2 unread messages from the contact form",)),),
        quiet=(holding(unread(0)),),
    ),
)
