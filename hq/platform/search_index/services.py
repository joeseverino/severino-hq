"""Maintain and reproject the rows drawn for search: those of each record
whose words are Python's to say. Any other is searched where it lies (``in_place``)."""

from collections.abc import Callable, Iterable
from functools import partial
from itertools import batched
from typing import Any

from django.db.models import QuerySet

from hq.platform.application.resources import resource_search_definitions
from hq.platform.application.search_contracts import COLUMNS, SearchDefinition
from hq.platform.core.database import ROWS, delete_by_rows, serialized

from .backends import search_backend
from .models import SearchDocument


def index_instance(definition: SearchDefinition, instance) -> None:
    _store(definition, (instance,))


def _store(definition: SearchDefinition, instances: Iterable[Any]) -> tuple[dict[str, int], tuple[str, ...]]:
    """Store each instance's search columns, writing only those that differ:
    how many rows were created and updated, and the object ids drawn.

    A row that stands as drawn is not written: no full-text entry and no
    revision. Rows that are new or changed are one statement, which inserts
    each or replaces its columns.
    """

    rows = {definition.object_id(instance): definition.columns(instance) for instance in instances}
    stored = {
        row.pop("object_id"): row
        for row in SearchDocument.objects.filter(scope=definition.scope, object_id__in=rows).values(
            "object_id", *COLUMNS
        )
    }
    written = [object_id for object_id, columns in rows.items() if stored.get(object_id) != columns]
    SearchDocument.objects.bulk_create(
        [SearchDocument(scope=definition.scope, object_id=object_id, **rows[object_id]) for object_id in written],
        update_conflicts=True,
        unique_fields=("scope", "object_id"),
        update_fields=(*COLUMNS, "updated_at"),
    )
    updated = sum(object_id in stored for object_id in written)
    return {"created": len(written) - updated, "updated": updated}, tuple(rows)


def remove_instance(definition: SearchDefinition, instance) -> None:
    SearchDocument.objects.filter(
        scope=definition.scope,
        object_id=definition.object_id(instance),
    ).delete()


def left() -> QuerySet[SearchDocument]:
    """The drawn rows of a record not drawn for search: the copies of one now
    searched in place, an older release's among them, and a gone extension's.
    No signal keeps them, so a word taken out of the record stays in its copy."""

    drawn = [each.scope for each in resource_search_definitions() if not each.in_place]
    return SearchDocument.objects.exclude(scope__in=drawn)


def reproject(progress: Callable[..., None] | None = None) -> dict[str, int]:
    """Draw every row again from its record, in batches, while search reads
    the rows as they stand; the records seen and the rows created, updated
    and deleted.

    As Discourse rebakes its posts: each row is redrawn in place by a
    background job, so a search mid-way finds a row as it was or as it is
    now, never a scope emptied for a rebuild. Each batch reads its records
    and writes their rows in one transaction, which runs again where another
    writer committed first (``serialized``), so a row is never drawn from a
    record older than the one a save just indexed. Rows no record here draws go (``left``).
    """

    definitions = [each for each in resource_search_definitions() if not each.in_place]
    total = sum(definition.model._default_manager.count() for definition in definitions)
    counts = {"seen": 0, "created": 0, "updated": 0, "deleted": 0}
    with search_backend.scrubbed_after():
        for definition in definitions:
            held: set[str] = set()
            after = None
            while batch := serialized(partial(_draw, definition, after)):
                written, ids, after = batch
                held.update(ids)
                counts["seen"] += len(ids)
                counts["created"] += written["created"]
                counts["updated"] += written["updated"]
                if progress is not None:
                    progress(percent=counts["seen"] * 100 // max(total, 1))
            counts["deleted"] += _remove_gone(definition, held)
        counts["deleted"] += delete_by_rows(left()).total()
    return counts


def _draw(definition: SearchDefinition, after: Any) -> tuple[dict[str, int], tuple[str, ...], Any] | None:
    """The batch of records after primary key ``after``, stored: what was
    written, their object ids and the last key; None past the last."""

    records = definition.model._default_manager.order_by("pk")
    instances = list((records.filter(pk__gt=after) if after is not None else records)[:ROWS])
    if not instances:
        return None
    return *_store(definition, instances), instances[-1].pk


def _remove_gone(definition: SearchDefinition, held: set[str]) -> int:
    """Delete the scope's rows no record drew, each once its record is
    confirmed gone in the deleting transaction, since one made after its
    batch was drawn wrote its own row; how many."""

    unheld = [
        object_id
        for object_id in SearchDocument.objects.filter(scope=definition.scope)
        .values_list("object_id", flat=True)
        .iterator()
        if object_id not in held
    ]

    def delete(chunk: tuple[str, ...]) -> int:
        present = definition.model._default_manager.filter(**{f"{definition.identifier_field}__in": chunk})
        kept = {str(each) for each in present.values_list(definition.identifier_field, flat=True)}
        return SearchDocument.objects.filter(scope=definition.scope, object_id__in=set(chunk) - kept).delete()[0]

    return sum(serialized(partial(delete, chunk)) for chunk in batched(unheld, ROWS, strict=False))
