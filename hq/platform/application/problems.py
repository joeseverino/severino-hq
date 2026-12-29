"""The open problems about one thing, for that thing's own page: the notifications whose subject is that page.

Nothing is detected here, and each answer is the reader's, through
``notification_sources.readable_by``.
"""

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from hq.platform.core.database import serialized

from .derivations import derivation
from .derived_inputs import NOTIFICATION_READS, composed_variant
from .first_seen import look_due, note_open
lazy from . import domains
lazy from .dashboard import gathered_rows
lazy from .findings.derived import finding_key
lazy from .findings.rules import rule_for
lazy from .findings.told import Kept, Told, every_row, told_to
lazy from .notification_sources import readable_by, standings
lazy from .notifications import about_urls, count_waiting, with_dismissals
lazy from .projection import projection_scope
lazy from .security import Principal
lazy from .tone import Tone


@derivation("notifications.by_subject", reads=NOTIFICATION_READS, vary=composed_variant)
def _by_subject() -> dict[str, tuple[Kept, ...]]:
    """Notifications' open items by each page one is about, or would be once its
    cause leaves (``_open_about``), in their order in Notifications."""

    found: dict[str, list[Kept]] = {}
    for item in gathered_rows(domains.domain_notifications(), standings()):
        if item["notice"]:
            continue
        for url in about_urls(item, quiet=True):
            found.setdefault(url, []).append(item)
    return {url: tuple(items) for url, items in found.items()}


def _open_about(url: str, principal: Principal) -> list[Any]:
    """The items about the page at ``url`` as ``principal`` stands with them,
    what follows from a cause they may not read, or dismissed, by itself."""

    items = readable_by(principal, list(_by_subject().get(url, ())))
    return [item for item in with_dismissals(items, principal) if url in about_urls(item)]


def problems_about(url: str, principal: Principal) -> tuple[Told, ...]:
    """The open problems whose subject is the page at ``url`` that ``principal`` may read, worst first.

    ``url`` is the page as ``entity_link`` addresses it, so a caller passes the
    link it already shows for the thing.
    """

    return tuple(told_to(item, principal) for item in _open_about(url, principal)) if url else ()


def _in_card(item: Mapping[str, Any], cards: frozenset[str]) -> bool:
    """Whether a card among ``cards`` draws Notifications' ``item``: one its rule
    declares, and never an urgent one, which a page draws above everything
    with its subject's own state."""

    rule = rule_for(item["rule"])
    return rule is not None and rule.card in cards and item["tone"] != Tone.SERIOUS


@dataclass(frozen=True, slots=True)
class About:
    """What a part of a page is about: the pages of its things (``urls``), the
    keys of findings about a part with no page, such as a controller
    (``keys``), and the links an item about it sits at or below, such as a
    repository's (``under``)."""

    urls: Iterable[str] = ()
    keys: Iterable[str] = ()
    under: Iterable[str] = ()
    # The things among its subject's many the part is about, such as a
    # container on its machine: an item about another of them is not its.
    parts: Iterable[str] = ()
    # The cards of the page it stands for: it holds only an item they draw (``_in_card``).
    cards: Iterable[str] = ()


@dataclass(frozen=True, slots=True)
class _Part:
    """One part of a page, as ``problems_by_part`` matches a notification against it."""

    name: str
    pages: frozenset[str]
    keys: frozenset[str]
    roots: tuple[str, ...]
    parts: frozenset[str]
    cards: frozenset[str]

    @classmethod
    def of(cls, name: str, about: About) -> _Part:
        return cls(
            name,
            frozenset(filter(None, about.urls)),
            frozenset(filter(None, about.keys)),
            tuple(root.rstrip("/") for root in about.under if root),
            frozenset(filter(None, about.parts)),
            frozenset(filter(None, about.cards)),
        )

    def holds(self, item: Mapping[str, Any]) -> bool:
        """Whether this part draws Notifications' ``item``, as its reader is told it."""

        return self.about(item) and (not self.cards or _in_card(item, self.cards))

    def about(self, item: Mapping[str, Any]) -> bool:
        """Whether Notifications' ``item`` is about this part, whoever reads it."""

        finding = item["finding"]
        if self.parts and finding.part and finding.part not in self.parts:
            return False
        link = str(item["url"] or "")
        return (
            (item["subject"] or {}).get("url") in self.pages
            or any(finding_key(each) in self.keys for each in finding.every)
            or any(link == root or link.startswith(f"{root}/") for root in self.roots)
        )


def _tests(parts: Mapping[str, About]) -> list[_Part]:
    return [_Part.of(name, about) for name, about in parts.items()]


def _rows_about(tests: Iterable[_Part]) -> list[Kept]:
    """Notifications' rows about any of the parts, whoever reads them."""

    # A held request is about no part of a page: it is decided on its own.
    kept = [entry for entry in domains.domain_notifications() if not entry["finding"].held]
    # What follows from a cause its reader may not read, or dismissed, stands by itself, so it is asked about too.
    return [
        row
        for row in gathered_rows(kept, standings())
        if any(test.about(each) for each in every_row(row) for test in tests)
    ]


def problems_by_part(parts: Mapping[str, About], principal: Principal) -> tuple[tuple[str, Told], ...]:
    """The open problems ``principal`` may read about any of several parts of
    a page, each with the first part it is about, in their order in Notifications."""

    tests = _tests(parts)
    found = []
    for item in with_dismissals(readable_by(principal, _rows_about(tests)), principal):
        name = next((test.name for test in tests if test.holds(item)), None)
        if not item["notice"] and name is not None:
            found.append((name, told_to(item, principal)))
    return tuple(found)


def tones_about(parts: Mapping[str, About]) -> tuple[Tone, ...]:
    """The tone of each open problem about any of ``parts``, whoever may read
    it: how a thing stands, which names none of what is wrong with it."""

    tests = _tests(parts)

    def held(rows: Iterable[Mapping[str, Any]]) -> Iterator[Tone]:
        for row in rows:
            if not any(test.holds(row) for test in tests):
                # A reader who is not told its cause is told what follows from it by itself.
                yield from held(row["consequences"])
            elif not row["notice"]:
                yield Tone(row["tone"])

    return tuple(held(_rows_about(tests)))


def problems_of(about: About, principal: Principal) -> tuple[Told, ...]:
    """The open problems ``principal`` may read about a page with no record
    of its own, such as the controller's, in their order in Notifications."""

    return tuple(item for _part, item in problems_by_part({"": about}, principal))


def grouped[R](found: Iterable[tuple[str, R]]) -> dict[str, tuple[R, ...]]:
    """What stands under each name, in order, such as ``problems_by_part``'s answer by part."""

    named: dict[str, list[R]] = {}
    for name, each in found:
        named.setdefault(name, []).append(each)
    return {name: tuple(held) for name, held in named.items()}


def beside(rows: Iterable[Mapping[str, Any]], parts: Iterable[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    """A record page's own ``rows`` (those above the page) less each press a
    row in one of its ``parts`` offers, which that part keeps beside what it
    is about, so one page never offers the same press twice; a row whose
    every press a part offers keeps its first, so it never loses its press.
    A press that leads to the page itself, where each part offers its own,
    is left off."""

    def at(press: Mapping[str, Any]) -> tuple[str, str]:
        return (press["method"], press["url"])

    def kept(row: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        here = (row.get("subject") or {}).get("url", "")
        presses = [press for press in row["presses"] if not here or at(press) != ("GET", here)]
        return [press for press in presses if at(press) not in offered] or presses[:1]

    offered = {at(press) for row in parts for press in row["presses"]}
    return tuple({**row, "presses": kept(row)} for row in rows)


def problem_counts(principal: Principal) -> dict[str, int]:
    """How many problems wait on ``principal`` about each page that has any:
    what Notifications holds open about it (``notifications.filter_items``'s
    ``about``), less what its person dismissed, so a count and the list it
    links to are the same items."""

    counts = {url: count_waiting(_open_about(url, principal)) for url in _by_subject()}
    return {url: count for url, count in counts.items() if count}


def note_open_problems() -> bool:
    """Take a look at what is open, when one is due; whether one was taken.

    Called where a report was just stored. A report that finds no look due
    costs one read.
    """

    if not look_due():
        return False
    with projection_scope():
        entries = domains.domain_notifications()
        open_now = tuple(finding_key(each) for entry in entries for each in entry["finding"].every)
    serialized(partial(note_open, open_now))
    return True
