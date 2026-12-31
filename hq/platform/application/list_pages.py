"""A table page drawn from one page of its resource's list read."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from math import ceil
from typing import TYPE_CHECKING, Any, override

from django.core.exceptions import BadRequest, ImproperlyConfigured
from django.db.models import QuerySet
from django.utils import timezone

from .integration_specs import (
    BEFORE_FIELD,
    SEARCH_FIELD,
    SINCE_FIELD,
    ListRead,
    ListSort,
    ResourceSpec,
    reversed_sort,
)
from .moments import moment
from .page_reads import Remedy, here
from .pages import DrawnPage
from .tables import Cell, DataTable, Field, Row, typed
from .ui import ended
lazy from .resources import InvalidResourceInput, list_resource, resource_registry
lazy from .security import web_principal

if TYPE_CHECKING:
    from .page_body import Part

# What a page's address calls the search its list reads as ``query``.
_SEARCH = "q"


def _local_field(value: str | None) -> str:
    """``value``, a moment its list took, as a date-time field shows it: in
    HQ's time zone, to the minute unless it names a second."""

    found = moment(value, naive="keep") if value else None
    if found is None:
        return ""
    local = timezone.localtime(found) if timezone.is_aware(found) else found
    return local.replace(tzinfo=None).isoformat(timespec="seconds" if local.second else "minutes")


def _menu(
    name: str, label: str, *, options: Sequence[dict[str, Any]] = (), fields: Sequence[dict[str, Any]] = ()
) -> dict[str, Any]:
    """A filter as its toolbar menu draws it: the boxes it ticks among the
    values offered, or the fields its values are typed in, and how many of
    them are asked."""

    asked = sum(each["selected"] for each in options) + sum(bool(each["value"]) for each in fields)
    return {"name": name, "label": label, "selected_count": asked, "options": options, "fields": fields}


class ListPageMixin(DrawnPage):
    """The table page of a resource kind: one page of the list its API and MCP
    read answer (``resources.list_resource``), searched, filtered, sorted and
    paged there, so a page and an agent's list agree row for row. The address
    is the list's query, its search as ``q``; its filters, toggles and sorts
    are the list's own. The view declares how a row is drawn, never which
    rows; its ``body`` stands between the toolbar and the table, and what is
    ``below`` under them."""

    # The ``ResourceSpec`` whose list read draws the page, by its name.
    resource = ""
    page_size = 25
    # A checkbox per row, for copying the selected rows' identifiers.
    table_selectable = False
    table_search_placeholder = "Search…"
    # What an empty list means ("No receipts yet."), a sentence beside it, and
    # False where the page's lead action is not a way to fill it.
    table_empty = ""
    table_empty_why = ""
    table_empty_remedy = True
    # The read set (``derived_inputs``) its rows are drawn from, where they
    # are drawn again as it changes.
    table_live = ""
    # Whether its rows are drawn from their records (``records``), so the list
    # read is asked for each item's identifier alone.
    draws_records = False
    collection: Mapping[str, Any]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not cls.resource:
            raise ImproperlyConfigured(f"{cls.__name__} names the resource whose list it draws.")

    @override
    def body(self) -> tuple[Part | None, ...]:
        return ()

    def below(self) -> tuple[Part | None, ...]:
        """What the page shows under its list."""

        return ()

    @property
    def table_columns(self) -> tuple[Field[Any], ...]:
        """The headings, each that sorts naming one of the list's sorts."""

        return ()

    @property
    def spec(self) -> ResourceSpec:
        return resource_registry()[self.resource]

    @property
    def listing(self) -> ListRead:
        if (listing := self.spec.listing) is None:
            raise ImproperlyConfigured(f"{self.resource!r} has no list read for {type(self).__name__} to draw.")
        return listing

    def list_query(self) -> dict[str, Any]:
        """The list's query as the address asks it: each field it names, a
        filter's several values one list, a page's worth."""

        asked: dict[str, Any] = {"limit": self.page_size}
        for name in self.spec.query.model_fields:
            values = [value.strip() for value in self.request.GET.getlist(_SEARCH if name == SEARCH_FIELD else name)]
            if (value := ",".join(value for value in values if value)) and name != "limit":
                asked[name] = value
        for name, allowed in self.scope().items():
            if chosen := [value for value in asked.pop(name, "").split(",") if value in allowed]:
                asked[name] = ",".join(chosen)
        # Unasked and unsearched, the list is read in the first order the page offers.
        if (offered := self.sorts()) and not asked.get("sort") and not asked.get(SEARCH_FIELD):
            asked["sort"] = offered[0].name
        return asked

    def sorts(self) -> tuple[ListSort, ...]:
        """The list's sorts its columns carry, each heading's and its reverse,
        in the list's order: an order over a value no column shows is never
        offered, nor is the page read in it."""

        carried = {
            each for column in self.table_columns if column.sort for each in (column.sort, reversed_sort(column.sort))
        }
        return tuple(sort for sort in self.listing.sorts if sort.name in carried)

    def scope(self) -> dict[str, tuple[str, ...]]:
        """The values of a filter this page always reads within, each filter
        by its name: the address chooses among them, the list is read within
        all of them when it chooses none, and the toolbar offers only them."""

        return {}

    def get(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        scoped = {name: ",".join(allowed) for name, allowed in self.scope().items()}
        try:
            self.collection = list_resource(
                self.resource,
                scoped | self.list_query(),
                principal=web_principal(request.user),
                strict=False,
                fields=[identifier] if self.draws_records and (identifier := self.spec.identifier) else None,
            )
        except InvalidResourceInput as exc:
            raise BadRequest(exc.reason) from exc
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        rows = self.rows(self.collection["items"])
        table = self.table()
        page, derived = context["page"], self.table_empty_remedy
        table["remedy"] = lambda: self.get_table_empty_remedy() or (page.remedy if derived else None)
        table["drawn"] = self.drawn(page.title, table, rows)
        return {
            **context,
            "object_list": rows,
            "table": table,
            "pages": self.pages(),
            "below": [each for each in self.below() if each is not None],
        }

    def drawn(self, label: str, table: dict[str, Any], rows: list[Any]) -> DataTable:
        """The page's rows as its columns declare each cell, one page of the
        list's own order, each keyed for its tick-box where rows are selected, and
        with none, why: nothing matches what narrows it, or what the page's
        ``table_empty`` says and what would fill it."""

        if undrawn := [column.label for column in table["columns"] if column.value is None]:
            raise ImproperlyConfigured(f"{type(self).__name__}'s columns {undrawn} declare no cell.")
        key = self.spec.identifier
        return DataTable(
            label,
            table["columns"],
            tuple(
                replace(
                    self.table_row(row, tuple(column.cell(row) for column in table["columns"])),
                    key=(row[key] if key else row.pk) if table["selectable"] else None,
                )
                for row in rows
            ),
            selectable=table["selectable"],
            sorted_by=table["selected_sort"],
            region={
                "empty": self.table_empty or ended(f"No {self.spec.label.lower()}"),
                "why": self.table_empty_why,
                "remedy": table["remedy"],
                "filtered": bool(table["active_count"]),
            },
        )

    def table_row(self, row: Any, cells: tuple[Cell, ...]) -> Row:
        """A row of the table, its cells as its columns declare them: with
        what may be done to its record and what it shows on its open line,
        where the page says so."""

        return Row(cells)

    @property
    def narrowed(self) -> bool:
        """Whether a search, a filter or a toggle is on."""

        filters, toggles = ({each.name for each in kind} for kind in (self.listing.filters, self.listing.toggles))
        return not self.list_query().keys().isdisjoint({SEARCH_FIELD, SINCE_FIELD, BEFORE_FIELD} | filters | toggles)

    def rows(self, items: list[dict[str, Any]]) -> list[Any]:
        """The page's items as its rows draw them, each by ``row``: for a page
        that adds to them what it reads for all of them in one query."""

        return [self.row(item) for item in items]

    def row(self, item: dict[str, Any]) -> Any:
        """One item as its row draws it: the item itself, or with what only
        the page says of it beside (a state as its pill takes it)."""

        return item

    def records(self, rows: QuerySet) -> list[Any]:
        """The page's records out of ``rows``, in the list's order, read in one
        query by the list's identifier: for a page that draws each row from its
        record (a form, a field the item leaves out) rather than from its item."""

        if not (key := self.spec.identifier):
            raise ImproperlyConfigured(f"{self.resource!r} names no identifier to read its records by.")
        ids = [str(item[key]) for item in self.collection["items"]]
        found = {str(pk): record for pk, record in rows.in_bulk(ids, field_name=key).items()}
        return [found[pk] for pk in ids]

    def table(self) -> dict[str, Any]:
        """What the toolbar and the headings draw."""

        listing, asked, offered = self.listing, self.list_query(), self.sorts()
        names = {sort.name for sort in listing.sorts}
        for column in self.table_columns:
            if column.sort and not {column.sort, f"-{column.sort}"} <= names:
                raise ImproperlyConfigured(
                    f"Column {column.label!r} sorts by {column.sort!r}, which its list never does."
                )
        filters, scope = [], self.scope()
        for each in listing.filters:
            if each.typed:
                # Its values grow with the records, so it is typed, never listed.
                field = {"name": each.name, "label": each.label, "value": asked.get(each.name, ""), "type": "search"}
                filters.append(_menu(each.name, each.label, fields=[field]))
                continue
            chosen = set(asked.get(each.name, "").split(",")) - {""}
            options = [
                {"value": value, "label": label, "selected": value in chosen}
                for value, label in each.options()
                if each.name not in scope or value in scope[each.name]
                if value in chosen or here(each.tools.get(value, ()))
            ]
            # A filter with nothing to choose (a year before any record has
            # one, a page scoped to one value) is left out.
            if len(options) > (each.name in scope):
                filters.append(_menu(each.name, each.label, options=options))
        if (span := self.span(asked)) is not None:
            filters.append(span)
        toggles = [
            {"name": toggle.name, "label": toggle.label, "selected": bool(asked.get(toggle.name))}
            for toggle in listing.toggles
            if toggle.name not in scope
        ]
        query = self.request.GET.get(_SEARCH, "")
        # A list that searches its own way keeps its order when searched.
        relevance = [("", "Relevance")] if query.strip() and self.spec.search else []
        default = offered[0].name if offered and not relevance else ""
        model = self.spec.search.model if self.spec.search else None
        return {
            "query": query,
            # A box only where the list reads a search: one that sends `q` to nothing narrows nothing.
            "search_placeholder": self.table_search_placeholder if SEARCH_FIELD in self.spec.query.model_fields else "",
            "filters": filters,
            "toggles": toggles,
            "sorts": offered,
            "sort_choices": [*relevance, *((sort.name, sort.label) for sort in offered)],
            "selected_sort": asked.get("sort", default),
            "columns": typed(self.table_columns, model),
            "selectable": self.table_selectable,
            "identifier": self.spec.identifier,
            "active_count": sum(item["selected_count"] for item in filters)
            + sum(bool(toggle["selected"]) for toggle in toggles)
            + bool(query.strip()),
            "live": self.table_live,
        }

    def span(self, asked: dict[str, Any]) -> dict[str, Any] | None:
        """The list's span as its menu draws it: a date-time field for each
        bound, holding what was asked in HQ's time zone."""

        if (span := self.listing.span) is None:
            return None
        bounds = [
            {"name": name, "label": label, "value": _local_field(asked.get(name)), "type": "datetime-local"}
            for name, label in ((SINCE_FIELD, "Since"), (BEFORE_FIELD, "Before"))
        ]
        return _menu("span", span.label, fields=bounds)

    def get_table_empty_remedy(self) -> Remedy | None:
        """What fills this list when it is empty, where the page's derived
        remedy is not it; None takes the derived one."""

        return None

    def pages(self) -> dict[str, Any] | None:
        """The turn to the pages beside this one and where it stands among
        them; none for a list one page holds."""

        read = self.collection
        if read["next"] is None and read["previous"] is None:
            return None
        return {
            "previous": read["previous"],
            "next": read["next"],
            "number": (read["previous"] or 0) + 1,
            "of": ceil(read["total"] / self.page_size) if read["total"] is not None else None,
        }
