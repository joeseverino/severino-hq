"""The open problems about one thing, for that thing's own page: the queue's items whose subject is that page.

Nothing is detected here, and each answer is the reader's, through
``attention.readable_by``.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from hq.platform.core.database import serialized

from .derivations import derivation
from .derived_inputs import QUEUE_READS, composed_variant
from .first_seen import look_due, note_open
lazy from . import domains
lazy from .action_items import about_urls, count_waiting, with_aside_state
lazy from .attention import readable_by
lazy from .dashboard import gathered_rows, offered_rows, queue_pages
lazy from .findings.derived import finding_key, rule_of
lazy from .findings.rules import rule_for
lazy from .projection import projection_scope
lazy from .security import Principal, person_of
lazy from .tone import Tone


@derivation("attention.by_subject", reads=QUEUE_READS, vary=composed_variant)
def _by_subject() -> dict[str, tuple[dict[str, Any], ...]]:
    """The queue's open items by the page each is about, in the queue's order."""

    found: dict[str, list[dict[str, Any]]] = {}
    for item in gathered_rows(domains.domain_attention_items(), queue_pages()):
        if item["notice"]:
            continue
        for url in about_urls(item):
            found.setdefault(url, []).append(item)
    return {url: tuple(items) for url, items in found.items()}


def problems_about(url: str, principal: Principal) -> tuple[dict[str, Any], ...]:
    """The open problems whose subject is the page at ``url`` that ``principal`` may read, worst first.

    ``url`` is the page as ``entity_link`` addresses it, so a caller passes the
    link it already shows for the thing.
    """

    return tuple(offered_rows(readable_by(principal, list(_by_subject().get(url, ()))), principal)) if url else ()


def _in_card(item: Mapping[str, Any], cards: frozenset[str]) -> bool:
    """Whether a card among ``cards`` draws the queue's ``item``: one its rule
    declares, and never an urgent one, which a page draws above everything
    with its subject's own state."""

    rule = rule_for(rule_of(item["key"]))
    return rule is not None and rule.card in cards and item.get("status") != Tone.SERIOUS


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
    """One part of a page, as ``problems_by_part`` matches a queue item against it."""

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

    def holds(self, entry: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
        """Whether the queue's ``item``, drawn from ``entry``, is about this part."""

        finding = entry["finding"]
        if self.parts and finding.part and finding.part not in self.parts:
            return False
        if self.cards and not _in_card(item, self.cards):
            return False
        link = str(item["url"] or "")
        return (
            (item["subject"] or {}).get("url") in self.pages
            or any(finding_key(each) in self.keys for each in (finding, *finding.consequences))
            or any(link == root or link.startswith(f"{root}/") for root in self.roots)
        )


def problems_by_part(parts: Mapping[str, About], principal: Principal) -> tuple[tuple[str, dict[str, Any]], ...]:
    """The open problems ``principal`` may read about any of several parts of
    a page, each with the first part it is about, in the queue's order."""

    tests = [_Part.of(name, about) for name, about in parts.items()]
    # A held request is about no part of a page: it is decided on its own.
    kept = [entry for entry in domains.domain_attention_items() if not entry["finding"].held]
    entries = list(zip(kept, gathered_rows(kept, queue_pages()), strict=True))
    found = []
    for entry, item in entries:
        for told in readable_by(principal, [item]):
            name = next((test.name for test in tests if test.holds(entry, told)), None)
            if not told["notice"] and name is not None:
                found.extend((name, row) for row in offered_rows((told,), principal))
    return tuple(found)


def problems_of(about: About, principal: Principal) -> tuple[dict[str, Any], ...]:
    """The open problems ``principal`` may read about a page with no record
    of its own, such as the controller's, in the queue's order."""

    return tuple(item for _part, item in problems_by_part({"": about}, principal))


def grouped(found: Iterable[tuple[str, Mapping[str, Any]]]) -> dict[str, tuple[Mapping[str, Any], ...]]:
    """``problems_by_part``'s answer by part, as a page draws each under its part."""

    by_part: dict[str, list[Mapping[str, Any]]] = {}
    for part, item in found:
        by_part.setdefault(part, []).append(item)
    return {part: tuple(items) for part, items in by_part.items()}


def beside(rows: Iterable[Mapping[str, Any]], parts: Iterable[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    """A record page's own ``rows`` (those above the page) less each press a
    row in one of its ``parts`` offers, which that part keeps beside what it
    is about, so one page never offers the same press twice; a row whose
    every press a part offers keeps its first, so it never loses its press.
    A press that leads to the page itself, where each part offers its own,
    is left off."""

    def press(step: Mapping[str, Any]) -> tuple[str, str] | None:
        return (step["link"].get("method", "GET"), step["link"]["url"]) if step["kind"] == "press" else None

    def here(row: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
        page = (row.get("subject") or {}).get("url", "")
        return bool(page) and press(step) == ("GET", page)

    def kept(steps: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        first = next((step for step in steps if press(step) is not None), None)
        if all(press(step) in offered for step in steps if press(step) is not None):
            return [step for step in steps if step is first or press(step) is None]
        return [step for step in steps if press(step) not in offered]

    offered = {key for row in parts for step in row["steps"] if (key := press(step)) is not None}
    return tuple({**row, "steps": kept([step for step in row["steps"] if not here(row, step)])} for row in rows)


def problem_counts(principal: Principal) -> dict[str, int]:
    """How many problems wait on ``principal`` about each page that has any:
    what Needs you holds open about it (``action_items.filter_items``'s
    ``about``), less what its person dismissed, so a count and the list it
    links to are the same items."""

    readable = {url: readable_by(principal, list(items)) for url, items in _by_subject().items()}
    flat = [item for items in readable.values() for item in items]
    marked = {item["key"]: item for item in with_aside_state(flat, person_of(principal))}
    counts = {url: count_waiting([marked[item["key"]] for item in items]) for url, items in readable.items()}
    return {url: count for url, count in counts.items() if count}


def note_open_problems() -> bool:
    """Take a look at what is open, when one is due; whether one was taken.

    Called where a report was just stored. A report that finds no look due
    costs one read.
    """

    if not look_due():
        return False
    with projection_scope():
        open_now = tuple(finding_key(entry["finding"]) for entry in domains.domain_attention_items())
    serialized(partial(note_open, open_now))
    return True
