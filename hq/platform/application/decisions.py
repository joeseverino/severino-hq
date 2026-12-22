"""The face of a queue card, from what its owner emitted. No reads, no new decisions.

A card says what is wrong, what it means, since when, and what to do, shown as
what it is: a button for a command HQ runs and for the check that reads again,
a step for a command or instruction (numbered only when there are several), a
sentence for why it cannot be done from here. Each action renders once.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any

from .tone import Urgency
lazy from .action_links import read_link, revived, with_lead
lazy from .capabilities import capability_spec
lazy from .entity_links import EntityLink
lazy from .findings.rules import rule_origin
lazy from .freshness import Freshness, freshness
lazy from .labels import restates
lazy from .moments import moment
lazy from .routes import reverse
lazy from .ui import ended
lazy from .web_addresses import web_url
lazy from .workflow_contracts import ActionLink


class Doing(StrEnum):
    """What an action item asks of the person it waits on, the group Needs
    you lists it under, in that order: `run` a command HQ carries out,
    `approve` a change, `yours` to do outside HQ, or `waiting` on work under
    way or on a time it settles by itself."""

    RUN = "run"
    APPROVE = "approve"
    YOURS = "yours"
    WAITING = "waiting"

    @property
    def label(self) -> str:
        return self.value.capitalize()


# A measure: a number and the word of its unit or count ("56 MB", "8,641 times").
_FIGURE = re.compile(r"\d[\d,.]*\s+[^\W\d_]+")
_ASIDE = re.compile(r"\([^)]*\)")


def doing(item: Mapping[str, Any]) -> Doing:
    """What ``item`` asks of its reader, from its own fields, never its
    rule's remedy: what settles on its own (work under way, a set time, or
    every press it has refused only for what ends by itself, ``settles``)
    waits, whatever it offers meanwhile; a request held for a decision, or
    a press that approves a change, is approved; any other press HQ carries
    out runs; and the rest (a link to where it is done, a step in words, a
    press refused for what a person clears) is theirs."""

    buttons = _buttons(item)
    usable = [action for action in buttons if not action.refusal]
    settling = bool(buttons) and not usable and all(action.settles for action in buttons)
    if item.get("under_way") or item.get("until") or settling:
        return Doing.WAITING
    if item.get("held") or any(_approves(action) for action in usable):
        return Doing.APPROVE
    return Doing.RUN if usable else Doing.YOURS


def _approves(action: ActionLink) -> bool:
    spec = capability_spec(action.capability)
    return spec is not None and spec.approves


def _link(action: ActionLink | Mapping[str, Any]) -> ActionLink:
    """An item's action as the link it is, from the form an item is serialized in."""

    return action if isinstance(action, ActionLink) else revived(action)


def _identity(action: ActionLink) -> tuple[str, str]:
    return (action.method, action.url)


def _next_step(item: Mapping[str, Any], actions: list[ActionLink], *, here: bool) -> tuple[list[ActionLink], str]:
    """The owner's named next step: a link to where it is done, or a sentence;
    nothing where a button already is it, by its address or by its words, as
    a press it leads with is (``dashboard._queue_item``), its title opens it, nor, drawn on its
    subject's own page (``here``), the list of every record of its kind."""

    said = str(item.get("action") or "").strip()
    url = item.get("url") or ""
    if (
        not said
        or (here and item.get("lists_its_kind"))
        or (url and url == item.get("opens"))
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


def _said(said: str, value: str) -> bool:
    """Whether ``said`` already says ``value``: each of its listed parts in a
    run of its words, or each measure it gives outside its parentheses, which
    only say those measures another way (a share of them). A figure alone is
    never taken as said, since a count in a title counts something else as
    often as the same."""

    parts = value.split(", ")
    if all(restates(said, part, inside=True) and not part.strip().isdigit() for part in parts):
        return True
    figures = _FIGURE.findall(_ASIDE.sub("", value))
    return bool(figures) and all(restates(said, figure, inside=True) for figure in figures)


def _facts(facts: Iterable[Mapping[str, Any]], said: str) -> list[dict[str, Any]]:
    """Facts by label, in the order first given: each label once, with every
    value it was given that ``said`` (the row's title and gist) does not
    already say, one that names a page as its link to it, the kind of thing
    it is said by its label."""

    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        label, text, url = fact["label"], fact["value"], fact["url"]
        if _said(said, text):
            continue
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


def _steps(item: Mapping[str, Any], said: set[str]) -> Iterable[Mapping[str, Any]]:
    """An item's steps but its presses, each without the words a control
    beside it says: a command under it stands alone, and an instruction it
    says whole keeps only its value and notes, else goes."""

    for step in item.get("steps", ()):
        if step["kind"] == "run" and step["label"] in said:
            yield {**step, "label": ""}
        elif step["kind"] == "do" and step["text"] in said:
            if step.get("value") or step.get("notes"):
                yield {**step, "text": ""}
        elif step["kind"] != "press":
            yield step


def decision(item: Mapping[str, Any], *, here: bool = False) -> dict[str, Any]:
    actions = _buttons(item)
    subject = item.get("subject") or {}
    links, advice = _next_step(item, actions, here=here)
    anchor = item_anchor(str(item.get("key", "")))
    said = {action.label for action in actions + links} | {item.get("action", "")}
    # A row offers one thing to do: the owner's named page leads it only
    # where no press would run, and otherwise is a read among its links,
    # but for the list of its kind, which the subject's page its title opens links.
    pressable = any(not action.refusal for action in actions)
    named = [] if pressable else links
    below = links if pressable and not (subject.get("url") and item.get("lists_its_kind")) else []
    title = " ".join(str(item.get(field) or "") for field in ("label", "claim", "detail"))
    return {
        **item,
        # A request that waits is decided on its own page; any other work's is its workflow's.
        "href": (item["standing"]["url"] if item.get("asked") and item.get("standing") else "")
        or item.get("opens")
        or subject.get("url")
        or item.get("url")
        or "",
        "anchor": anchor,
        "page": _own_page(item, subject, anchor),
        "urgency": Urgency.of(item["status"], notice=bool(item.get("notice"))),
        "actions": _one_primary(actions + named, named),
        "links": [*below, *map(_link, item.get("links", ()))],
        "doing": doing(item),
        "late": _late(item),
        "facts": _facts(item.get("facts", ()), title),
        "origin": _origin(item),
        "advice": advice,
        "reason": item.get("no_help_reason", ""),
        "steps": list(_steps(item, said)),
    }
