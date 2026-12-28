"""The records a record is linked to, each kind named and ordered one way; none of a section that is off."""

from typing import Any

from django.db.models import Manager, QuerySet

from ..domains import there


def _linked(related: QuerySet | Manager, field: str, *order: str) -> list[Any]:
    return list(there(related).order_by(*order).values_list(field, flat=True))


def slugs(related: QuerySet | Manager) -> list[str]:
    return _linked(related, "slug", "slug")


def newest_expenses(related: QuerySet | Manager) -> list[int]:
    return _linked(related, "id", "-date", "-id")


def recorded_expenses(related: QuerySet | Manager) -> list[int]:
    """In the order HQ took them in."""

    return _linked(related, "id", "id")
