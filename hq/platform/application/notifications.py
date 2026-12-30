"""Which notifications a person has dismissed, and Notifications under what each asks.

A notification is open until its owner stops raising it. A person who will not
act on one now dismisses it: it leaves their notifications and their counts and waits
below until the revision dismissed (``item_revision``) moves or it is raised
again after clearing. Dismissing one never touches another. A row that
says several findings at once is dismissed as each of them (``marks``), so how
HQ groups or words them never brings one back.
"""

import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, TypedDict

from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from pydantic import Field

from hq.platform.core.audit import record_operation
from hq.platform.core.demo_mode import stored_values
from hq.platform.core.models import DismissedNotification

from .asks import DONE, LIVE
from .command_fields import Describe, RequiredText
from .derivations import derivation
from .derived_inputs import MARK_READS
from .labels import say
from .moments import moment
from .projection import projection_scope
from .quoted import Quoted
from .routes import reverse
from .security import Principal, has_a_person, person, person_of
from .tone import Phrase, Tone
from .ui import counted
from .url_query import with_query
lazy from . import dashboard
lazy from .action_links import pressing_each
lazy from .decisions import Doing, decision, doing
lazy from .findings.model import Finding, rule_of
lazy from .findings.rules import rule_for
lazy from .findings.told import Told, of_those_left, standing_rows
lazy from .workflow_contracts import ActionLink

# How long a dismissal's mark outlives its item before it is deleted. A mark
# never hides an item raised again after it (``with_dismissals``).
FORGET_AFTER = timedelta(days=30)

# The capabilities a person dismisses notifications, and restores them, through.
DISMISS = "notification.dismiss"
# The route a family's one press posts to, which runs each item's own press as drawn.
PRESS_EACH = "notifications_press_each"
RESTORE = "notification.restore"
# Dismiss's mode that takes every row a part of Notifications shows.
ALL = "all"
AUDIT_LABEL = "Notifications"
# The longest key an item has, and the longest revision a row names.
ITEM_KEY_LENGTH = 200
REVISION_LENGTH = 16


# What one row names: the item's key (``item_key``) and the revision it was drawn at.
type RowKey = Annotated[RequiredText, Field(max_length=ITEM_KEY_LENGTH), Describe("The item's key.")]
type RowRevision = Annotated[
    str,
    Field(pattern=f"^[A-Za-z0-9]{{1,{REVISION_LENGTH}}}$"),
    Describe("The row's revision when Notifications showed it."),
]


@dataclass(frozen=True, slots=True)
class DismissCommand:
    # Rows as each was drawn, key to revision (``row_value``): dismissed at that revision.
    rows: Annotated[
        dict[RowKey, RowRevision],
        Describe(api="Items as Notifications showed them, each with its revision then."),
    ] = field(default_factory=dict)
    # Items by key, dismissed at the revision Notifications holds now.
    keys: Annotated[list[str], Describe(api="Notifications to dismiss at their current revision.")] = field(
        default_factory=list
    )


@dataclass(frozen=True, slots=True)
class RestoreCommand:
    keys: Annotated[list[str], Describe(api="The dismissed notifications to restore.")]


def item_key(source_id: str, key: str) -> str:
    # An item is identified by what it is about: its source and its finding's key (``findings.fold.finding_key``).
    return f"{source_id}:{key}"[:ITEM_KEY_LENGTH]


def item_revision(finding: Finding) -> str:
    """What makes a dismissed item come back.

    Something to resolve returns when it gets worse or stands for more, never
    because its wording moved. A notice has nothing to get worse: it returns
    when the occurrence it tells of moves (``Notice.occurrence``).
    """

    seen = ["notice", finding.notice.written] if finding.notice else [finding.severity, finding.count or 1]
    # A dismissal's revision is stored as this digest of spaced JSON; on
    # digest's form every item dismissed would come back.
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest()[:REVISION_LENGTH]


def sortable(item: Mapping[str, Any]) -> bool:
    """Whether a reader may dismiss ``item``: a held request, or begun work
    that waits on an approval (``Finding.decided``), is decided, never dismissed,
    so it waits until decided, and work under way is followed until it ends; no mark hides either."""

    return not item.get("held") and not item.get("decided") and not item.get("under_way")


def _each(item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The findings ``item`` says at once, each as its own row; itself for any other."""

    return item["consequences"] if item.get("grouped") else [item]


def marks(item: Mapping[str, Any]) -> dict[str, str]:
    """What dismissing ``item`` marks: each finding it says, by its own key, at its own revision."""

    return {each["key"]: each["revision"] for each in _each(item) if sortable(each)}


def _person(reader: Principal) -> tuple[str, str, str]:
    return (reader.interface, reader.actor, reader.person_key)


@derivation("notifications.marks", reads=MARK_READS, vary=_person)
def _marks(reader: Principal) -> dict[str, tuple[str, datetime]]:
    """What ``reader``'s person dismissed: each item's key, the revision they
    dismissed and when, one read however many parts of a page ask."""

    held = DismissedNotification.objects.filter(user=person_of(reader))
    return {key: (revision, read_at) for key, revision, read_at in held.values_list("key", "revision", "read_at")}


def with_dismissals(items: Iterable[Mapping[str, Any]], reader: Principal) -> list[dict[str, Any]]:
    """The items as ``reader``'s person stands with them, and what follows
    from each: whether they dismissed it (``dismissed``), and without the work
    that ended well which they did, since nothing of it is left to show.

    A mark hides the revision it was made at, and only while the item stands
    as it stood then: one raised anew since (its ``since`` after the mark,
    which a cleared item's return moves) is back in Notifications. A row that
    says several is dismissed once each is; until then it says those that are
    not, and each that is stands as a row of its own. What follows
    from one dismissed, and was said beneath it, stands by itself
    (``_released``).
    """

    held = _marks(reader) if has_a_person(reader) else {}

    def dismissed(item: Mapping[str, Any]) -> bool:
        return sortable(item) and all(sortable(each) and _hidden(each, held.get(each["key"])) for each in _each(item))

    def stood(found: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        told = [{**item, "dismissed": dismissed(item), "consequences": stood(item["consequences"])} for item in found]
        return [item for item in told if not (item["dismissed"] and (item.get("standing") or {}).get("state") == DONE)]

    def standing(found: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
        for item in found:
            left = [each for each in _each(item) if not dismissed(each)]
            if sortable(item) and 0 < len(left) < len(_each(item)):
                yield of_those_left(item, left)
                yield from standing(filter(dismissed, _each(item)))
                continue
            yield item
            if dismissed(item):
                yield from standing(row for each in _each(item) for row in _released(each))

    return stood(standing(items))


def _released(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What stands by itself once ``item`` is dismissed: what follows from it
    that it said, and any more severe than it is on its own. One that only
    says it again of one record was answered with it (``Finding.quiet``)."""

    own = item["finding"].own_severity.rank if item["consequences"] else 0
    return standing_rows(
        each for each in item["consequences"] if not each["quiet"] or each["finding"].severity.rank < own
    )


def _hidden(item: Mapping[str, Any], mark: tuple[str, datetime] | None) -> bool:
    if mark is None or mark[0] != item["revision"]:
        return False
    since = moment(item.get("since") or "")
    return since is None or since <= mark[1]


def count_waiting(items: Iterable[Mapping[str, Any]]) -> int:
    """How many of ``items``, already carrying their state, wait on their
    reader: the header's count, the bell's and every count over a list of
    them. An item's ``count`` is what it stands for (four containers failing
    one check) and is shown on the item, not summed into the badge."""

    return len(asking(items))


def asking(items: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The ``items`` that ``count_waiting`` counts."""

    return [item for item in split_waiting(items)[0] if _asks(item)]


def moves(items: Iterable[Mapping[str, Any]]) -> bool:
    """Whether that count may move while its page is open: work is under way,
    whose end can change it, or an item waits that a press there answers."""

    return any(item.get("under_way") or _asks(item) for item in items if not item["dismissed"])


def _asks(item: Mapping[str, Any]) -> bool:
    """Whether ``item`` waits on its reader: a request held for their decision,
    or anything else but work that waits its turn, runs or ended well, which
    its row follows and asks nothing of them (a run that failed, or left
    something to do, is theirs)."""

    if item.get("held"):
        return True
    state = (item.get("standing") or {}).get("state")
    return not item.get("under_way") and state not in LIVE and not _ended_well(item)


def _ended_well(item: Mapping[str, Any]) -> bool:
    """Whether the work ``item`` follows is done and left nobody anything to do."""

    standing = item.get("standing") or {}
    return not item.get("held") and standing.get("state") == DONE and not Tone(standing["tone"]).acted_on


def split_waiting[Item: Mapping[str, Any]](items: Iterable[Item]) -> tuple[list[Item], list[Item]]:
    """What waits, as what needs doing and what is only being told.

    The one place that draws the line, from what each item says of itself, so
    the Notifications page, the dashboard and any count agree on it.
    """

    waiting = [item for item in items if not item["dismissed"]]
    return (
        [item for item in waiting if not item.get("notice")],
        [item for item in waiting if item.get("notice")],
    )


@stored_values()
def set_dismissed(user, keys, *, dismissed: bool, current: Iterable[Mapping[str, Any]]) -> None:
    """Dismiss the named items (at their current revision), or restore them.

    Only items that exist now can be dismissed. Marks for items that have gone
    are kept for a while, then forgotten.
    """

    named = {item["key"]: marks(item) for item in current if not dismissed or sortable(item)}
    live = {key: revision for each in named.values() for key, revision in each.items()}
    # One a row says beside others is named by its own key too, as ``get_findings`` tells it.
    named = {key: {key: revision} for key, revision in live.items()} | named
    wanted = {key: revision for each in keys for key, revision in named.get(each, {}).items()}
    with transaction.atomic():
        if dismissed:
            dismiss_rows(user, wanted)
        else:
            restore_rows(user, wanted)
        old = DismissedNotification.objects.filter(user=user, read_at__lt=timezone.now() - FORGET_AFTER)
        old.exclude(key__in=live).delete()


# What heads the work that ended well, which asks nothing of its reader.
ENDED = "Done"


def by_doing(items: list[Told]) -> list[dict[str, Any]]:
    """Notifications under what each item asks of its reader (``decisions.doing``),
    the urgent first whatever they ask and work that ended well last, families
    folded, their order in Notifications kept within each."""

    urgent = str(Tone.SERIOUS.urgency)
    groups: dict[str, list[Told]] = {urgent: [], **{each.label: [] for each in Doing}, ENDED: []}
    for item in items:
        asks = ENDED if _ended_well(item) else doing(item).label
        groups[urgent if item["severity"] == Tone.SERIOUS else asks].append(item)
    return [whole(found, label)[0] for label, found in groups.items() if found]


def at_a_glance(items: list[Told], short: int) -> tuple[list[Told], int]:
    """What a glance at Notifications reads of ``items``, what waits, and how
    many more it leaves to their page: the held requests, what else is yours
    to approve (``decisions.doing``) and the work a person set going, at any
    length, which stays from their press until its outcome was shown
    (``instances.OUTCOME_SHOWN``), then whatever else waits on its reader
    while the whole stays ``short``, each in the order its page lists them
    (``by_doing``), the urgent first."""

    listed = [item for group in by_doing(items) for item in group["items"]]
    going = dashboard.going()
    # A held request stands while its Approve is refused too, when it only waits.
    kept = [item for item in listed if item["held"] or doing(item) is Doing.APPROVE or item["instance"] in going]
    others = [item for item in listed if item not in kept and _asks(item)]
    room = max(short - len(kept), 0)
    # The count of what is left out takes a row, so one alone is drawn in it.
    drawn = others if len(others) <= room + 1 else others[:room]
    return [*kept, *drawn], len(others) - len(drawn)


def whole(items: list[Told], label: str = "") -> list[dict[str, Any]]:
    """``items`` as the one group of a part of Notifications, under ``label``, families folded."""

    return [{"id": slugify(label), "label": label, "items": items, "entries": families(items)}] if items else []


def families(items: list[Told], *, fold: bool = True) -> list[dict[str, Any]]:
    """``items`` as Notifications' entries: each family of more than one folded
    under its name where the first (and so its worst) of it stands, any other
    item an entry of its own. A fold is drawn under its family's name, so only
    a named family folds, and never what waits on a decision, each read before
    it is approved; with ``fold`` false every item stands alone."""

    entries: dict[tuple[str, Any], dict[str, Any]] = {}
    for item in items:
        named = fold and bool(item["family"]) and doing(item) is not Doing.APPROVE
        entry = entries.setdefault(
            ("family", family_id(item)) if named else ("item", len(entries)),
            {"family": item["family"] if named else "", "id": family_id(item) if named else "", "items": []},
        )
        entry["items"].append(item)
    return [_entry(entry) for entry in entries.values()]


def _entry(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry as its row draws it. A folded family says what is inside while
    closed (its worst item and how many more) and offers what its items do."""

    folded = bool(entry["family"]) and len(entry["items"]) > 1
    # Under its heading an item says only what the heading leaves unsaid.
    items = [{**item, "title": item["in_family"]} for item in entry["items"]] if folded else entry["items"]
    return {
        **entry,
        "items": items,
        "folded": folded,
        "severity": items[0]["severity"],
        "summary": f"{items[0]['title']}, and {len(items) - 1} more" if folded else "",
        "lead": _offered(items) if folded else [],
    }


def _offered(items: list[dict[str, Any]]) -> list[ActionLink]:
    """What a family's row offers: the recommended action every item shares,
    which acts on them all; else, where two or more items each offer a press
    of one command at an address of its own, one press that runs each at the
    address drawn (``PRESS_EACH``), counting them; else nothing beside the
    fold that opens them. An item whose press is refused is not counted and
    keeps its own row's."""

    decided = [decision(item)["actions"] for item in items]
    common = set.intersection(*({(action.method, action.url) for action in actions} for actions in decided))
    shared = [action for action in decided[0] if action.recommended and (action.method, action.url) in common][:1]
    presses = [press for actions in decided if (press := _press(actions)) is not None]
    if shared or len(presses) < 2 or len({press.capability for press in presses}) > 1:
        return shared
    named = reverse(PRESS_EACH, kwargs={"name": presses[0].capability})
    return [pressing_each(presses, with_query(named, {"press": [press.url for press in presses]}))]


def _press(actions: list[ActionLink]) -> ActionLink | None:
    """An item's recommended press, where it posts a command that would run now."""

    return next(
        (
            each
            for each in actions
            if each.recommended and each.method == "POST" and each.capability and not each.refusal
        ),
        None,
    )


def family_id(item: Told) -> str:
    """A family, named apart from another source's family of the same name."""

    return f"{item['source_id']}:{item['family']}"


def of_family(items: list[Told], named: str) -> list[Told]:
    """The items of the family ``families`` gave that id."""

    return [item for item in items if item["family"] and family_id(item) == named]


def row_value(item: dict[str, Any]) -> str:
    """What a row's own button names, a line for each finding it says
    (``marks``): the revision it was drawn with, then its key.

    Carrying the revision is what lets one item be dismissed without composing
    every notification again to look it up.
    """

    return "\n".join(f"{revision} {key}" for key, revision in marks(item).items())


def named_rows(values) -> dict[str, str]:
    """Key to revision, for each well-formed value a row's button posted."""

    named: dict[str, str] = {}
    for line in (line for value in values for line in str(value).splitlines()):
        revision, _, key = line.partition(" ")
        if key and len(key) <= ITEM_KEY_LENGTH and 0 < len(revision) <= REVISION_LENGTH and revision.isalnum():
            named[key] = revision
    return named


@stored_values()
def dismiss_rows(user, rows: dict[str, str]) -> None:
    """Dismiss the named rows at the revisions they were drawn with.

    Nothing is composed and nothing is checked against what is raised now: a row
    names only itself, the mark is the reader's own, and one for a revision
    that is not the current one does not hide the item.
    """

    now = timezone.now()
    DismissedNotification.objects.bulk_create(
        [DismissedNotification(user=user, key=key, revision=revision, read_at=now) for key, revision in rows.items()],
        update_conflicts=True,
        unique_fields=["user", "key"],
        update_fields=["revision", "read_at"],
    )


@stored_values()
def restore_rows(user, keys) -> int:
    """Restore the named items, needing nothing but their keys; how many were dismissed."""

    return DismissedNotification.objects.filter(user=user, key__in=list(keys)).delete()[0]


def filter_items(
    items: list[Told],
    *,
    query: str = "",
    severity: str = "",
    source: str = "",
    about: str = "",
) -> list[Told]:
    """The items matching an exact severity and source, and words in their text.

    ``about`` keeps the items about the page at that address (``about_urls``).
    """

    query = query.strip().casefold()
    severity = severity.strip()
    source = source.strip()
    about = about.strip()
    return [
        item
        for item in items
        if (not severity or item["severity"] == severity)
        and (not source or item["source_id"] == source)
        and (not about or about in about_urls(item))
        and (not query or query in " ".join((item["source"], item["title"], item["gist"], item["action"])).casefold())
    ]


def about_urls(item: Mapping[str, Any], *, quiet: bool = False) -> tuple[str, ...]:
    """The pages an item is about: its subject's, and each of what follows
    from it and is said beneath it, so it stands on the page of each and is
    counted there; with ``quiet``, of what follows from it unsaid too."""

    return tuple(_about(item, quiet=quiet))


def about_choices(items: Iterable[Mapping[str, Any]]) -> tuple[tuple[str, str], ...]:
    """``(url, name)`` of each page any of ``items`` is about, what the
    ``about`` filter narrows to, by name."""

    named = {url: label for item in items for url, label in _about(item).items()}
    return tuple(sorted(named.items(), key=lambda choice: choice[1].casefold()))


def _about(item: Mapping[str, Any], *, quiet: bool = False) -> dict[str, str]:
    beneath = (each for each in item.get("consequences", ()) if quiet or not each["quiet"])
    subjects = (item.get("subject"), *(each.get("subject") for each in beneath))
    return {subject["url"]: subject["label"] for subject in subjects if subject and subject.get("url")}


def _audit(did: str, keys: Iterable[str], principal: Principal) -> None:
    """The row saying ``principal`` ``did`` this to the notifications ``keys``
    names: one by its title, several by how many, each title in the detail. One
    whose title is no longer kept is said by the rule its key names."""

    told = dashboard.titles(principal)
    titles = [told.get(key) or getattr(rule_for(rule_of(key)), "title", key) for key in dict.fromkeys(keys)]
    one = len(titles) == 1
    said = say(t"{Phrase(did)}: {Quoted(titles[0])}") if one else f"{did} {counted(len(titles), 'notification')}"
    record_operation(AUDIT_LABEL, said, metadata={} if one else {"titles": titles}, user=person(principal))


def dismiss(command: DismissCommand, *, principal: Principal) -> NotificationsActedOn:
    """Dismiss notifications for the person asking: the ``notification.dismiss`` capability.

    A row names itself and its revision, so it composes nothing. Items named by
    key alone are dismissed as Notifications holds them now, which is read once
    and only for them.
    """

    user = person(principal)
    with transaction.atomic():
        dismiss_rows(user, command.rows)
        if command.keys:
            with projection_scope():
                set_dismissed(user, command.keys, dismissed=True, current=dashboard.readable_notifications(principal))
        count = len(command.rows) + len(command.keys)
        _audit("Dismissed", (*command.rows, *command.keys), principal)
    return {"ok": True, "count": count}


class NotificationsActedOn(TypedDict):
    """How many items the call dismissed or restored."""

    ok: Literal[True]
    count: Annotated[int, Describe("How many items it dismissed or restored.")]


def restore(command: RestoreCommand, *, principal: Principal) -> NotificationsActedOn:
    """Restore dismissed notifications for the person asking: the ``notification.restore`` capability."""

    user = person(principal)
    with transaction.atomic():
        if restore_rows(user, command.keys) < len(set(command.keys)):
            # A row that says several holds no mark of its own, so Notifications says which it names.
            with projection_scope():
                set_dismissed(user, command.keys, dismissed=False, current=dashboard.readable_notifications(principal))
        _audit("Restored", command.keys, principal)
    return {"ok": True, "count": len(command.keys)}
