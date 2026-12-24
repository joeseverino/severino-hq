"""The records a record is linked to, each kind named and ordered one way."""

from django.db.models import Manager, QuerySet


def slugs(related: QuerySet | Manager) -> list[str]:
    return list(related.order_by("slug").values_list("slug", flat=True))


def newest_expenses(related: QuerySet | Manager) -> list[int]:
    return list(related.order_by("-date", "-id").values_list("id", flat=True))
