"""Who did each act on a record: the first audit row that made or changed it,
read for everything one page names in one query."""

from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any

from django.db.models import Case, Exists, OuterRef, Q, Value, When

lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.audit_words import who
lazy from hq.platform.core.models import AuditLog

from .derivations import written_with
from .doors import Attribution
from .projection import read_once


@dataclass(frozen=True)
class Acts:
    """The records ``ids`` names, of any of ``object_types``, whose first audit
    row (of ``action``, and changing the field ``changed``, given either) says
    who did each."""

    object_types: tuple[str, ...]
    ids: Iterable[object]
    action: str = ""
    changed: str = ""
    # Who each record says did it itself, for one no row records.
    own: Mapping[str, Attribution] = field(default_factory=dict)


def who_did_each(*asked: Acts) -> list[dict[str, Attribution]]:
    """Who did each act ``asked`` names, by id, for each of ``asked`` in its
    order, read in one query: a page naming records of several kinds asks once, and a record of one kind
    is never taken for another's of the same id. A part of the page asking
    again for any of ``asked``, alone or with others, is answered by that one
    query (``read_once``)."""

    wanted = [frozenset(str(one) for one in acts.ids) for acts in asked]
    keys = [
        f"acts.who_did_each:{(acts.object_types, sorted(ids), acts.action, acts.changed)!r}"
        for acts, ids in zip(asked, wanted, strict=True)
    ]
    found = read_once("|".join(keys), lambda: _who_did_each(asked, wanted))
    for key, each in zip(keys, found, strict=True):
        # Kept as a call asking for that part alone keeps it.
        read_once(key, partial(list, (each,)))
    return [{**acts.own, **each} for acts, each in zip(asked, found, strict=True)]


def _who_did_each(asked: Sequence[Acts], ids: Sequence[frozenset[str]]) -> list[dict[str, Attribution]]:
    each = []
    for place, (acts, wanted) in enumerate(zip(asked, ids, strict=True)):
        # Asked about no record it still asks, so a page costs the same
        # whether it names none or many.
        condition = Q(object_type__in=acts.object_types) & (Q(object_id__in=wanted) if wanted else Q(pk__lt=0))
        if acts.action:
            condition &= Q(action=acts.action)
        if acts.changed:
            condition &= Q(metadata__changes__has_key=acts.changed)
        each.append((place, condition))
    found: list[dict[str, Attribution]] = [{} for _ in asked]
    rows = AuditLog.objects.filter(Q(*(condition for _place, condition in each), _connector=Q.OR))
    if any(acts.action == AuditLog.Action.CREATED for acts in asked):
        rows = rows.annotate(retried=_made_in_its_like())
    # Which act a row answers, which only a call asking for several has to be told.
    if len(each) > 1:
        rows = rows.annotate(asked=Case(*(When(condition, then=Value(place)) for place, condition in each)))
    labels = {label for acts in asked for label in acts.object_types}
    records = frozenset(model._meta.db_table for model, label in audited_labels().items() if label in labels)
    # A record's audit row is written in the transaction that writes the
    # record, and changes after only when its user is deleted, a write to the
    # user table read with it: who did each moves with the records.
    reading = written_with(AuditLog._meta.db_table, records) if len(records) == len(labels) else nullcontext()
    with reading:
        # A record has few rows of an act, so the first is kept as they are read.
        for row in rows.select_related("user").order_by("created_at", "pk"):
            answers = found[getattr(row, "asked", 0)]
            if row.object_id not in answers:
                answers[row.object_id] = replace(who(row), retried=getattr(row, "retried", False))
    return found


def _made_in_its_like() -> Exists:
    """Whether a row that created a record was written in the operation of an earlier one of the same
    kind and name: the same work, which HQ asked for again as that ended. A step that only follows another is named apart."""

    earlier = AuditLog.objects.filter(
        action=AuditLog.Action.CREATED,
        object_type=OuterRef("object_type"),
        object_id=OuterRef("operation_id"),
        object_repr=OuterRef("object_repr"),
    )
    return Exists(earlier.exclude(object_id=OuterRef("object_id")).exclude(object_repr=""))


def asking(model: type, records: Iterable[Any], *, changed: str = "") -> Acts:
    """The audit rows that created each of ``records`` (or first changed its
    field ``changed``: a decision's), of ``model``, under its audit label,
    read with others' by ``who_did_each``. Each record holds who asked for it,
    which answers for work HQ asked itself for: that leaves no row."""

    label, held = audited_labels()[model], list(records)
    ids = [record.pk for record in held]
    if changed:
        return Acts((label,), ids, AuditLog.Action.UPDATED, changed)
    own = {str(record.pk): Attribution(record.requested_actor, record.requested_interface) for record in held}
    return Acts((label,), ids, AuditLog.Action.CREATED, own=own)


def asked_by(model: type, records: Iterable[Any]) -> dict[str, Attribution]:
    """Who asked for each of ``records`` (a held change, a queued operation),
    by id (``asking``)."""

    (found,) = who_did_each(asking(model, records))
    return found
