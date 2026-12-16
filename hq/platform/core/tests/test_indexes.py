"""Every index a model declares, the host's and each composed extension's,
serves a newest-first list.

SQLite scans an index in either direction with the rowid as its last key,
always ascending, so an ascending key serves ``created_at DESC, id DESC`` read
backwards. A key stored descending cannot be read in that order, and the list
sorts its whole table instead (sqlite.org/queryplanner.html, "Sorting By
Index"). Django's ``Index`` takes a descending key as a field written ``"-x"``
or an expression's ``.desc()``, and an extension declares its indexes with
Django directly, so no type of the host's can refuse one as it is written:
this test reads every model the process loads, and the extension check runs it
with the extension installed (tools/pipeline/check-plugin.sh).
"""

from django.apps import apps
from django.db import models
from django.db.models.expressions import OrderBy
from django.test import SimpleTestCase


def _ascending(declared: models.Index | models.UniqueConstraint) -> str | None:
    """``declared`` written ascending, or None when no key of it is descending."""

    fields = tuple(declared.fields)
    expressions = tuple(declared.expressions)
    if not any(name.startswith("-") for name in fields) and not any(
        isinstance(expression, OrderBy) and expression.descending for expression in expressions
    ):
        return None
    if fields:
        return f"{type(declared).__name__}(fields={tuple(name.removeprefix('-') for name in fields)!r})"
    keys = ", ".join(
        repr(expression.expression if isinstance(expression, OrderBy) else expression) for expression in expressions
    )
    return f"{type(declared).__name__}({keys})"


class IndexOrderTests(SimpleTestCase):
    def test_no_model_stores_an_index_key_descending(self):
        descending = [
            f"{model._meta.label} {declared.name}: write it {ascending}"
            for model in apps.get_models()
            for declared in (
                *model._meta.indexes,
                *(c for c in model._meta.constraints if isinstance(c, models.UniqueConstraint)),
            )
            if (ascending := _ascending(declared))
        ]

        self.assertEqual(descending, [], "SQLite reads only an ascending index newest first with its id tie-break.")
