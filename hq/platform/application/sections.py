"""The card a section answers on the dashboard, and Watching's own.

Each record domain words its figures in its app (``<app>/dashboard.py``), in
the card shape here, so host and extension cards draw through one loop.
"""

from typing import Any
lazy from datetime import timedelta

from hq.platform.application.routes import reverse

from .answer_clock import reached
from .card_items import Counted
lazy from .github_profile import accounts, profile, profiles
lazy from .moments import moment

# A new section needs no template change to appear.
Card = dict[str, Any]


def card(*, id: str, label: str | Counted, url: str, value: str = "", detail: str = "") -> tuple[Card, ...]:
    """One card, as the tuple a section answers.

    A section with nothing to report answers ``()`` instead, so it stops
    occupying a tile on the page checked every day and lights up on its own
    the moment it has something to say, with no flag to set.
    """

    drawn: Card = {"id": id, "label": label, "url": url}
    if value:
        drawn["value"] = value
    if detail:
        drawn["detail"] = detail
    return (drawn,)


# The Projects and Publishing cards sit beside the calendar, which always
# shows six weeks, so six rows fill each card.
CALENDAR_ROWS = 6


# ----- Watching --------------------------------------------------------------


def watching() -> tuple[Card, ...]:
    """What is new in what you watch: advisories published in the last month,
    else releases. HQ has one operator, so the linked account is theirs; with
    more than one there is no single "you" and the card stays away."""

    # A profile is only ever read for a signed-in person's own linked account,
    # so its reading names them. A profile no account links is nobody's and is
    # not counted: the Starred repos page asks for the account rather than
    # showing 0.
    held = profiles()
    linked = set(accounts()) if held else set()
    logins = tuple(login for login in held if login in linked)
    if len(logins) != 1:
        return ()
    found = profile(logins[0])
    if found is None:
        return ()
    month = timedelta(days=30)

    def recent(stamp: str) -> bool:
        when = moment(stamp) if stamp else None
        return when is not None and not reached(when + month)

    advisories = sum(1 for repo in found["watched"] for item in repo["advisories"] if recent(item["published_at"]))
    releases = sum(1 for repo in found["watched"] if repo["release"] and recent(repo["release"]["published_at"]))
    # A number and what it counts, like the cards beside it; the rest is the page.
    if advisories:
        return card(
            id="hq.watching",
            label=Counted(advisories, "Advisory on starred repos", "Advisories on starred repos"),
            url=reverse("watching"),
        )
    return card(
        id="hq.watching",
        label=Counted(releases, "Release on starred repos", "Releases on starred repos"),
        url=reverse("watching"),
    )
