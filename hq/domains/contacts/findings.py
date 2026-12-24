"""What Contacts holds that waits on a person: messages from the contact form not yet read."""

from hq.platform.application.findings.model import FindingRule
from hq.platform.application.findings.steps import Do, Yours
from hq.platform.application.records.findings import Backlog, backlog
from hq.platform.application.security import internal_principal

from . import inbox


def _unread() -> int:
    """Unread submissions from the public site, as the last read of its store
    left them. An unreachable store reports nothing outstanding: the outage is
    its connection's to report."""

    return inbox.unread(internal_principal("contacts"))[0]


RULES: tuple[FindingRule, ...] = (
    backlog(
        "contacts-unread",
        "Unread messages",
        Backlog(
            one="unread message from the contact form",
            many="unread messages from the contact form",
            counts="Unread",
            opens_as="Read messages",
            route="contacts:list",
            query={"status": "unread"},
            count=_unread,
        ),
        remedy=Yours(
            Do("Read each message, and reply where one asks for it.", label="Read messages"),
            "A reply is yours to write.",
        ),
        bar="a message from the contact form is unread",
    ),
)
