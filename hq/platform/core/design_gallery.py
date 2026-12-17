"""The Design page's gallery: the component catalog drawn as the Design page
and, below it, a page of each part's states.

The catalog is test code, so it reaches HQ through this module alone (an import
contract in pyproject.toml). The image draws the markup its build wrote; a
checkout draws the catalog as it stands.
"""

import json
from functools import cache
from pathlib import Path
from typing import TypedDict

from django.conf import settings
from django.utils.safestring import mark_safe

lazy from hq.platform.core.tests.browser import catalog

# The Design page's own address among the gallery's pages.
INDEX = ""


class Drawn(TypedDict):
    """One page of the gallery: its title, what its part is, and its markup."""

    title: str
    about: str
    body: str


def drawn() -> dict[str, Drawn]:
    """Every page of the gallery as the catalog draws it, by its address below the Design page."""

    return {address: _drawn(address) for address in (INDEX, *catalog.SHELVES)}


def _drawn(address: str) -> Drawn:
    if address == INDEX:
        return {"title": "", "about": "", "body": catalog.index_body()}
    shelf = catalog.SHELVES[address]
    about = shelf.part.about if shelf.part else ""
    return {"title": shelf.title, "about": about, "body": catalog.shelf_body(address)}


@cache
def _built(path: Path) -> dict[str, Drawn] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def page(address: str) -> Drawn | None:
    """The page at ``address`` below the Design page (``INDEX`` for the
    page itself), drawn alone where the server names no file, else as the
    build wrote it; None where it has no such page or wrote no file."""

    path = settings.SEVERINO_DESIGN_GALLERY
    if path is not None:
        found = (_built(Path(path)) or {}).get(address)
    elif address == INDEX or address in catalog.SHELVES:
        found = _drawn(address)
    else:
        found = None
    if found is None:
        return None
    # The catalog's own markup, drawn by HQ's templates.
    return Drawn(title=found["title"], about=found["about"], body=mark_safe(found["body"]))  # noqa: S308


def write(path: Path) -> int:
    """Draw the gallery into ``path``, returning its size in bytes."""

    body = json.dumps(drawn()).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return len(body)
