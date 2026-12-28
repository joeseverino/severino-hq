"""Contacts' own part of the dashboard: its newest messages."""

from hq.platform.application.linked import Linked
from hq.platform.application.page_body import Section
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.ui import measured

from . import inbox


def panel(*, principal: Principal) -> Section:
    """The rows the controller last read: reading them asks no one, so the
    card is drawn with the page and nothing arrives after it."""

    unread = inbox.unread(principal)[0]
    return Section(
        "Messages",
        short_list("Messages", map(inbox.line, inbox.recent(principal))),
        counted=False,
        aside=measured(unread, "unread") if unread else None,
        more=Linked("All messages", reverse("contacts:list")),
    )
