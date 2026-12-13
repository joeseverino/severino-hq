"""The face of a queue card, from what its owner emitted. No reads, no new decisions.

A card says what is wrong, what it means, since when, and what to do, shown as
what it is: a button for a command HQ runs and for the check that reads again,
a step for a command or instruction (numbered only when there are several), a
sentence for why it cannot be done from here. Each action renders once.
"""

import hashlib
from collections.abc import Mapping
from typing import Any

from .tone import Urgency
lazy from .action_links import read_link, revived, with_lead
lazy from .entity_links import EntityLink, web_url
lazy from .findings.rules import rule_origin
lazy from .freshness import Freshness, freshness
lazy from .moments import moment
lazy from .routes import lists_many, reverse
lazy from .ui import ended
lazy from .workflow_contracts import ActionLink


def _link(action: ActionLink | Mapping[str, Any]) -> ActionLink:
    """An item's action as the link it is, from the form an item is serialized in."""

    return action if isinstance(action, ActionLink) else revived(action)


def _identity(action: ActionLink) -> tuple[str, str]:
    return (action.method, action.url)


def _next_step(item: Mapping[str, Any], actions: list[ActionLink], *, here: bool) -> tuple[list[ActionLink], str]:
    """The owner's named next step: a link to where it is done, or a sentence;
    nothing where a button already is it, by its address or by its words, as
    a press it leads with is (``dashboard._queue_item``), nor, drawn on its
    subject's own page (``here``), a page of many things that leads away from it."""

    said = str(item.get("action") or "").strip()
    url = item.get("url") or ""
    if (
        not said
        or (here and lists_many(url))
        or any(action.label == said or (url and _identity(action) == ("GET", url)) for action in actions)
    ):
        return [], ""
    # A next step said as a label is a link; said as a sentence it is advice.
    if not url or said.endswith("."):
        return [], said
    return [read_link("open", said, url)], ""


def _late(item: Mapping[str, Any]) -> Freshness | None:
    """The reading a row is drawn from, said on the row only once it is out
    of date for its kind."""

    kind = item.get("reads", "")
    reading = freshness(kind, moment(item.get("observed_at", ""))) if kind else None
    return reading if reading is not None and reading.stale else None


def _one_primary(actions: list[ActionLink], named: list[ActionLink]) -> list[ActionLink]:
    """The first recommended action leads, else the owner's named page; every
    other is a plain button, so a card never shows two of equal weight
    competing to be the fix."""

    lead = next((index for index, action in enumerate(actions) if action.recommended), None)
    if lead is None and named:
        lead = actions.index(named[0])
    return [with_lead(action, leads=index == lead) for index, action in enumerate(actions)]


def _facts(facts: Any) -> list[dict[str, Any]]:
    """Facts by label, in the order first given: each label once, with every
    value it was given, one that names a page as its link to it, the kind of
    thing it is said by its label."""

    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        label, text, url = fact["label"], fact["value"], fact["url"]
        link = EntityLink(text, url, external=bool(web_url(url)), kind_label=label) if url else None
        grouped.setdefault(label, []).append({"text": text, "link": link, "code": fact["code"]})
    return [{"label": label, "values": values} for label, values in grouped.items()]


def _origin(item: Mapping[str, Any]) -> dict[str, Any]:
    """Why an item is as urgent as it is, in its raiser's words (``Insight.why``)
    and what clears it (``Insight.clears``), then what raised it: the domain and
    the key it raised it under, and for a finding its rule and where that is
    declared. ``panel`` is the id its panel and the pill that opens it share,
    short since a page writes it five times for each item."""

    key = str(item.get("key", ""))
    _, finding, rest = key.partition(":finding:")
    rule = rule_origin(rest.split(":", 1)[0]) if finding else None
    why, clears = item.get("why", ""), item.get("clears", "")
    return {
        "why": f"{why} {ended(f'Clears once {clears}')}" if why and clears else why,
        "source": item.get("source", ""),
        "key": key,
        "panel": f"origin-{_digest(key)}",
        **(rule or {}),
    }


def item_anchor(key: str) -> str:
    """Where an item's card is on the queue page, stable while its key is."""

    return f"item-{_digest(key)}"


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _own_page(item: Mapping[str, Any], subject: Mapping[str, Any], anchor: str) -> str:
    """The page that shows an item's whole card: the thing it is about, the
    held request it describes (``Insight.held``), or the queue with its card
    in view."""

    if subject.get("url"):
        return subject["url"]
    if item.get("url") and item.get("held"):
        return item["url"]
    return f"{reverse('action_items')}#{anchor}"


def _buttons(item: Any) -> list[ActionLink]:
    """An item's own actions, then its presses, each once."""

    actions = [_link(action) for action in item.get("actions", ())]
    presses = [_link(step["link"]) for step in item.get("steps", ()) if step["kind"] == "press"]
    for action in presses:
        if _identity(action) not in {_identity(known) for known in actions}:
            actions.append(action)
    return actions


def decision(item: Mapping[str, Any], *, here: bool = False) -> dict[str, Any]:
    actions = _buttons(item)
    subject = item.get("subject") or {}
    links, advice = _next_step(item, actions, here=here)
    anchor = item_anchor(str(item.get("key", "")))
    # A command under a control that says what it does stands alone.
    said = {action.label for action in actions + links} | {item.get("action", "")}
    steps = [
        {**step, "label": ""} if step["kind"] == "run" and step["label"] in said else step
        for step in item.get("steps", ())
        if step["kind"] != "press"
    ]
    return {
        **item,
        "href": subject.get("url") or item.get("url") or "",
        "anchor": anchor,
        "page": _own_page(item, subject, anchor),
        "urgency": Urgency.of(item["status"], notice=bool(item.get("notice"))),
        "actions": _one_primary(actions + links, links),
        "late": _late(item),
        "facts": _facts(item.get("facts", ())),
        "origin": _origin(item),
        "advice": advice,
        "reason": item.get("no_help_reason", ""),
        "steps": steps,
    }
