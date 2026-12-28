"""A country by the name a reader knows it by, from the two-letter code a provider sends."""

from functools import cache
from pathlib import Path
from zoneinfo import TZPATH


@cache
def _names() -> dict[str, str]:
    """Each country's name by its ISO 3166 code, off the table the platform's
    time zone data ships; none where it ships none."""

    tables = (Path(root, "iso3166.tab") for root in TZPATH)
    table = next((each for each in tables if each.is_file()), None)
    lines = table.read_text(encoding="utf-8").splitlines() if table else ()
    # The two letters, a tab, the name.
    return {line[:2]: line[3:] for line in lines if line and not line.startswith("#")}


def country_name(code: str) -> str:
    """``code``'s country, or ``code`` itself where the table names none."""

    return _names().get(code, code)
