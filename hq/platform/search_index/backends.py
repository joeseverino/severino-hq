"""Swappable indexed-search backend used by the table query engine."""

import shlex
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Protocol, override

from django.db import connection
from django.db.models import Func, IntegerField, QuerySet
from django.db.models.expressions import Expression

SnippetParts = list[tuple[str, bool]]
# The object ids each scope leaves out of a match, for a reader not told of every record.
type Untold = Mapping[str, QuerySet]
NONE_UNTOLD: Untold = frozendict()


class SearchBackend(Protocol):
    """Ranked hits from the index.

    One order holds everywhere: best rank first, and hits of equal rank by
    object id, compared as text. A hit's position in its scope is therefore
    the same whether it is read for one scope, for several, or as a list's
    relevance column.
    """

    def search_scopes(
        self, *, scopes: Sequence[str], query: str, limit: int, untold: Untold = NONE_UNTOLD
    ) -> dict[str, list[tuple[str, SnippetParts]]]:
        """Return each scope's first ``limit`` hits as (object id, snippet parts).

        Only the named scopes are read, without the object ids ``untold``
        names in one. A scope with no hit has no key.
        """

    def position(self, *, scope: str, query: str, limit: int, identifier: Expression) -> Expression | None:
        """Return an expression for a row's 1-based position among the hits.

        ``identifier`` is the row's object id as text. The expression is NULL
        for a row that is not among the first ``limit`` hits, so one
        annotation both filters a queryset and orders it. None for an empty
        query.
        """

    def scrubbed_after(self) -> AbstractContextManager[None]:
        """Within the block, the words a change takes out of the index are
        scrubbed once at its end rather than row by row, for work that
        changes a large share of the rows."""


def _fts_query(query: str) -> str:
    try:
        terms = shlex.split(query)
    except ValueError:
        terms = query.split()
    escaped = [term.replace('"', '""') for term in terms[:8] if term]
    return " AND ".join(f'"{term}"*' for term in escaped)


# The one statement that ranks. ``rank`` is FTS5's bm25 score, lower is
# better; object id breaks a tie, so the order is total and does not depend on
# how the index happens to store its rows. An FTS5 auxiliary function is only
# valid in the query that reads the FTS table with MATCH, which is why the
# rank is read here and a snippet is read by a second, plain reference.
_RANKED_SQL = """
    SELECT search.rowid AS id,
           document.scope AS scope,
           document.object_id AS object_id,
           ROW_NUMBER() OVER (
               PARTITION BY document.scope
               ORDER BY search.rank, document.object_id
           ) AS position
    FROM search_index_fts AS search
    JOIN search_index_searchdocument AS document
      ON document.id = search.rowid
    WHERE search_index_fts MATCH %s AND document.scope IN ({scopes}){untold}
"""

# A hit's passage, cut from its body (column 2, after its title and its
# identifiers) whichever column the match landed in: with no match there, its
# body's first words.
SNIPPET = "snippet(search_index_fts, 2, char(2), char(3), ' … ', 16)"

# CROSS JOIN fixes the loop order: the match is walked once and each row is
# probed against the few kept hits, rather than the match being reopened once
# per kept hit.
_SNIPPETS_SQL = """
    SELECT ranked.scope,
           ranked.object_id,
           {snippet}
    FROM search_index_fts
    CROSS JOIN (
        SELECT * FROM ({ranked}) WHERE position <= %s
    ) AS ranked
    WHERE search_index_fts MATCH %s AND ranked.id = search_index_fts.rowid
    ORDER BY ranked.scope, ranked.position
"""

# A scalar subquery per row, over hits that are ranked once: MATERIALIZED
# keeps the ranking out of the per-row loop.
_POSITION_SQL = """(
    WITH ranked AS MATERIALIZED ({ranked})
    SELECT ranked.position
    FROM ranked
    WHERE ranked.object_id = {identifier} AND ranked.position <= %s
)"""


def _ranked_sql(scopes: Sequence[str], untold: str = "") -> str:
    """The ranking statement for this many scopes; only placeholders vary."""
    return _RANKED_SQL.format(scopes=", ".join(["%s"] * len(scopes)), untold=untold)


def _untold_sql(untold: Untold) -> tuple[str, list[object]]:
    """The condition that leaves ``untold`` out before a hit is ranked or counted, and its parameters."""

    said, params = "", []
    for scope, ids in untold.items():
        sql, held = ids.query.sql_with_params()
        said += f" AND NOT (document.scope = %s AND document.object_id IN ({sql}))"
        params += [scope, *held]
    return said, params


class IndexPosition(Func):
    """A row's position among the ranked hits of one scope, NULL when absent."""

    def __init__(
        self,
        identifier: Expression,
        *,
        expression: str,
        scope: str,
        limit: int,
    ) -> None:
        super().__init__(identifier, output_field=IntegerField())
        self.expression = expression
        self.scope = scope
        self.limit = limit

    @override
    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        (source,) = self.get_source_expressions()
        identifier, identifier_params = compiler.compile(source)
        sql = _POSITION_SQL.format(ranked=_ranked_sql([self.scope]), identifier=identifier)
        return sql, (self.expression, self.scope, *identifier_params, self.limit)


# snippet() marks matched tokens with control characters that cannot appear
# in the indexed text, so the split into (text, is_match) parts is unambiguous
# and the renderer escapes text and markup independently.
_MATCH_START = "\x02"
_MATCH_END = "\x03"


def snippet_parts(raw: str) -> SnippetParts:
    """Split marker-delimited snippet text into (text, is_match) parts, each
    of the body's lines it crosses parted from the next as one line's parts are."""
    parts: SnippetParts = []
    for chunk in raw.replace("\n", " · ").split(_MATCH_START):
        if _MATCH_END in chunk:
            match, rest = chunk.split(_MATCH_END, 1)
            if match:
                parts.append((match, True))
            if rest:
                parts.append((rest, False))
        elif chunk:
            parts.append((chunk, False))
    return parts


# The most index pages one step of a scrub merges: a step holds the write lock for tens of milliseconds.
PAGES = 64


def _set(command: str, rank: int) -> int:
    """Give the index one of FTS5's commands; how many rows the connection changed doing it."""

    with connection.cursor() as cursor:
        before = connection.connection.total_changes
        cursor.execute("INSERT INTO search_index_fts(search_index_fts, rank) VALUES (%s, %s)", [command, rank])
        return connection.connection.total_changes - before


class SQLiteFTS5Backend:
    def search_scopes(
        self, *, scopes: Sequence[str], query: str, limit: int, untold: Untold = NONE_UNTOLD
    ) -> dict[str, list[tuple[str, SnippetParts]]]:
        expression = _fts_query(query)
        if not expression or not scopes:
            return {}
        without, held = _untold_sql(untold)
        sql = _SNIPPETS_SQL.format(snippet=SNIPPET, ranked=_ranked_sql(scopes, without))
        params: list[Any] = [expression, *scopes, *held, limit, expression]
        hits: dict[str, list[tuple[str, SnippetParts]]] = {}
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            for scope, object_id, raw in cursor.fetchall():
                hits.setdefault(scope, []).append((object_id, snippet_parts(raw)))
        return hits

    def position(self, *, scope: str, query: str, limit: int, identifier: Expression) -> Expression | None:
        expression = _fts_query(query)
        if not expression:
            return None
        return IndexPosition(identifier, expression=expression, scope=scope, limit=limit)

    @contextmanager
    def scrubbed_after(self) -> Iterator[None]:
        # Every other write keeps secure-delete, which rewrites each index page
        # a replaced word is on: on a large index, nearly all of what a redraw
        # costs. Off, the words are only marked, and merging the whole index
        # drops them, a step at a time until one changes nothing
        # (sqlite.org/fts5.html, the merge command).
        _set("secure-delete", 0)
        try:
            yield
        finally:
            _set("secure-delete", 1)
            pages = -PAGES
            while _set("merge", pages) > 1:
                pages = PAGES


search_backend: SearchBackend = SQLiteFTS5Backend()
