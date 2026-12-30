"""How HQ's search asks SQLite's full-text indexes: what matches, in what order, and the passage shown."""

import shlex
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

from django.db import connection
from django.db.models import CharField, F, Func, IntegerField, QuerySet
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast

from hq.platform.application.search_contracts import SearchDefinition

from .in_place import index_of

SnippetParts = list[tuple[str, bool]]
# The records each scope leaves out of a match, for a reader not told of every one.
type Untold = Mapping[str, QuerySet]
NONE_UNTOLD: Untold = frozendict()
# What a hit is known by: its record's own number where it is searched in
# place, else the object id its drawn row is filed under.
type Key = int | str


def _fts_query(query: str) -> str:
    # SQLite ends a text at a null byte, so one parts two words.
    query = query.replace("\0", " ")
    try:
        terms = shlex.split(query)
    except ValueError:
        terms = query.split()
    escaped = [term.replace('"', '""') for term in terms[:8] if term]
    return " AND ".join(f'"{term}"*' for term in escaped)


# The full-text table of the rows drawn for search (``SearchDocument``).
DRAWN = "search_index_fts"

# One scope's hits, ranked by FTS5's bm25 score, lower is better, a word in the
# title worth ten in the body and one in the identifiers five, so a thing
# searched by its name leads what mentions it, and of equals the newest leads. An FTS5 auxiliary function
# is only valid in the query that reads its table with MATCH, which is why the
# rank is read here and a snippet by a second, plain reference.
_IN_PLACE_SQL = """
    SELECT rowid AS id, rowid AS key,
           ROW_NUMBER() OVER (ORDER BY bm25({index}, 10, 5), rowid DESC) AS position
    FROM {index}
    WHERE {index} MATCH %s{untold}
"""
_DRAWN_SQL = """
    SELECT search.rowid AS id, document.object_id AS key,
           ROW_NUMBER() OVER (ORDER BY bm25(search_index_fts, 10, 5), search.rowid DESC) AS position
    FROM search_index_fts AS search
    JOIN search_index_searchdocument AS document ON document.id = search.rowid
    WHERE search_index_fts MATCH %s AND document.scope = %s{untold}
"""

# A hit's passage, cut from its body (column 2, after its title and its
# identifiers) whichever column the match landed in: with no match there, its
# body's first words.
#
# CROSS JOIN fixes the loop order: the match is walked once and each row is
# probed against the few kept hits, rather than the match being reopened once
# per kept hit.
_SNIPPETS_SQL = """
    SELECT %s, ranked.key, snippet({index}, 2, char(2), char(3), ' … ', 16), ranked.position
    FROM {index}
    CROSS JOIN (SELECT * FROM ({ranked}) WHERE position <= %s) AS ranked
    WHERE {index} MATCH %s AND ranked.id = {index}.rowid
"""

# A scalar subquery per row, over hits that are ranked once: MATERIALIZED
# keeps the ranking out of the per-row loop.
_POSITION_SQL = """(
    WITH ranked AS MATERIALIZED ({ranked})
    SELECT ranked.position
    FROM ranked
    WHERE ranked.key = {key} AND ranked.position <= %s
)"""


def _key(definition: SearchDefinition) -> F | Cast:
    """What the index knows a record by, as a query of its table reads it."""

    return F("pk") if definition.in_place else Cast(F(definition.identifier_field), CharField())


def _ranked(definition: SearchDefinition, expression: str, untold: QuerySet | None = None) -> tuple[str, str, list]:
    """The full-text table ``definition``'s records are searched in, and the
    statement that ranks its hits, with its parameters. ``untold`` is left out
    before a hit is ranked or counted."""

    without, held = "", ()
    if untold is not None:
        sql, held = untold.order_by().values_list(_key(definition)).query.sql_with_params()
        without = f" AND {'rowid' if definition.in_place else 'document.object_id'} NOT IN ({sql})"
    if definition.in_place:
        index = index_of(definition)
        return index, _IN_PLACE_SQL.format(index=index, untold=without), [expression, *held]
    return DRAWN, _DRAWN_SQL.format(untold=without), [expression, definition.scope, *held]


class IndexPosition(Func):
    """A row's position among the ranked hits of one scope, NULL when absent."""

    def __init__(self, definition: SearchDefinition, *, expression: str, limit: int) -> None:
        super().__init__(_key(definition), output_field=IntegerField())
        self.expression = expression
        self.definition = definition
        self.limit = limit

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        (source,) = self.get_source_expressions()
        key, key_params = compiler.compile(source)
        _index, ranked, params = _ranked(self.definition, self.expression)
        return _POSITION_SQL.format(ranked=ranked, key=key), (*params, *key_params, self.limit)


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


def _set(command: str, *rank: int) -> None:
    """Give the drawn rows' index one of FTS5's commands."""

    with connection.cursor() as cursor:
        columns, values = ("search_index_fts, rank", "%s, %s") if rank else ("search_index_fts", "%s")
        cursor.execute(f"INSERT INTO search_index_fts({columns}) VALUES ({values})", [command, *rank])  # noqa: S608 - FTS5's own columns


class SQLiteFTS5Backend:
    """Ranked hits from the index.

    One order holds everywhere: best rank first, and of equals the newest. A
    hit's position in its scope is therefore the same whether it is read for
    one scope, for several, or as a list's relevance column.
    """

    def search_scopes(
        self, *, scopes: Sequence[SearchDefinition], query: str, limit: int, untold: Untold = NONE_UNTOLD
    ) -> dict[str, list[tuple[Key, SnippetParts]]]:
        """Each scope's first ``limit`` hits as (key, snippet parts), in one
        statement. Only the named scopes are read, without the records
        ``untold`` holds of one. A scope with no hit has no key."""

        expression = _fts_query(query)
        if not expression or not scopes:
            return {}
        parts, params = [], []
        for definition in scopes:
            index, ranked, asked = _ranked(definition, expression, untold.get(definition.scope))
            parts.append(_SNIPPETS_SQL.format(index=index, ranked=ranked))
            params += [definition.scope, *asked, limit, expression]
        hits: dict[str, list[tuple[Key, SnippetParts]]] = {}
        with connection.cursor() as cursor:
            cursor.execute(" UNION ALL ".join(parts) + " ORDER BY 1, 4", params)
            for scope, key, raw, _position in cursor.fetchall():
                hits.setdefault(scope, []).append((key, snippet_parts(raw)))
        return hits

    def matched(self, rows: QuerySet, definition: SearchDefinition, *, query: str, limit: int) -> QuerySet | None:
        """Those of ``rows`` among the first ``limit`` hits, each with its
        1-based position among them as ``_search_rank``; None for an empty query."""

        expression = _fts_query(query)
        if not expression:
            return None
        if definition.in_place:
            # The match names the rows to read, so the table is never walked for them.
            index = index_of(definition)
            rows = rows.filter(pk__in=RawSQL(f"SELECT rowid FROM {index} WHERE {index} MATCH %s", [expression]))  # noqa: S608, S611 - a table HQ names
        position = IndexPosition(definition, expression=expression, limit=limit)
        return rows.annotate(_search_rank=position).filter(_search_rank__isnull=False)

    @contextmanager
    def scrubbed_after(self) -> Iterator[None]:
        """Within the block, the words a change takes out of the drawn rows'
        index are scrubbed once at its end rather than row by row, for work
        that changes a large share of the rows."""

        # Every other write keeps secure-delete, which rewrites each index page
        # a replaced word is on: on a large index, nearly all of what a redraw
        # costs. Off, the words are only marked, and the index built again from
        # the rows that stand holds none of them. Few records are drawn, so it
        # is one short statement (sqlite.org/fts5.html, the rebuild command).
        _set("secure-delete", 0)
        try:
            yield
        finally:
            _set("secure-delete", 1)
            _set("rebuild")


search_backend = SQLiteFTS5Backend()
