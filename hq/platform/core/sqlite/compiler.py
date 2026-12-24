"""Django's SQL compilers, whose reads refuse to answer with a private column
raw while a demo shows stand-ins (``private_fields``), and to lock a row
outside a transaction, which holds no lock."""

from collections.abc import Iterator
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.models import Count, Exists, Lookup, Subquery
from django.db.models.expressions import Col
from django.db.models.sql import compiler
from django.db.models.sql.compiler import SQLDeleteCompiler, SQLInsertCompiler, SQLUpdateCompiler
from django.db.models.sql.where import WhereNode
from django.db.transaction import TransactionManagementError

from hq.platform.core.demo_mode import showing_demo

__all__ = ["SQLAggregateCompiler", "SQLCompiler", "SQLDeleteCompiler", "SQLInsertCompiler", "SQLUpdateCompiler"]


class RawPrivateRead(ImproperlyConfigured):
    """A query, run while stand-ins are shown, that answers with a private column and no record to read it off."""


def _refuse_raw(query: Any) -> None:
    """Raise for a private column ``query`` selects outside a record."""

    if found := next(_raw(query), None):
        raise RawPrivateRead(
            f"{found.model.__name__}.{found.name} is private, and this query selects it raw. "
            "Read it off the record, and add amounts up from the records."
        )


def _raw(query: Any) -> Iterator[Any]:
    selected = () if query.default_cols else query.select
    for expression in (*selected, *query.annotation_select.values()):
        yield from _columns(expression)
    inner = getattr(query, "inner_query", None)
    for part in (*query.combined_queries, *((inner,) if inner else ())):
        yield from _raw(part)


def _columns(expression: Any) -> Iterator[Any]:
    # A count and a yes or no are facts, which a demo shows as they are.
    if expression is None or isinstance(expression, Count | Exists | Lookup | WhereNode):
        return
    if isinstance(expression, Col):
        if vars(expression.target).get("private_kind"):
            yield expression.target
    elif isinstance(expression, Subquery):
        yield from _raw(expression.query)
    else:
        for part in expression.get_source_expressions():
            yield from _columns(part)


class SQLCompiler(compiler.SQLCompiler):
    def execute_sql(self, *args, **kwargs):
        # Django's own refusal, which it makes only where a row lock is SQL. The
        # transaction a test case holds is no caller's, so it does not count.
        if self.query.select_for_update and all(
            block._from_testcase  # type: ignore[attr-defined]  # private, left out of django-stubs
            for block in self.connection.atomic_blocks
        ):
            raise TransactionManagementError("select_for_update cannot be used outside of a transaction.")
        if showing_demo():
            _refuse_raw(self.query)
        return super().execute_sql(*args, **kwargs)


class SQLAggregateCompiler(compiler.SQLAggregateCompiler, SQLCompiler):
    pass
