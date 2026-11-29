"""What a page costs once, apart from what it costs per record it draws, read
from what ``page_costs.cost`` measured, so a page that drew more records reads
as more rows, never as a heavier page. The release's page and the perf table
both read them."""

from collections.abc import Mapping


def page_queries(measured: Mapping[str, int]) -> int:
    """The first of each statement it sent; every repeat is its ``repeated_queries``."""

    return measured["queries"] - measured["repeated_queries"]


def page_bytes(measured: Mapping[str, int]) -> int:
    """Its HTML outside its records' rows."""

    return measured["html_bytes"] - measured["row_html_bytes"]


def bytes_per_row(measured: Mapping[str, int]) -> float | None:
    """The HTML each record's rows take, on average; None where it drew none."""

    return measured["row_html_bytes"] / measured["rows"] if measured.get("rows") else None
