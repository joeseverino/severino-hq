"""dev:look's pages of the saved demo: ``demo/<path>`` is the page the demo's
static host serves at that path, its query riding along as an address carries
it, and ``demo/all`` each page the demo's own check loads
(``demo_check.sample``). The look asks them of the site ``demo:build`` saved,
served as ``browser:demo`` serves it (``demo.serve``), so the probes judge
what a visitor of the published demo is drawn."""

import json
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings

from tools.demo_check import sample
from tools.task import estate_name, estate_path, is_estate

DEMO = "demo"
ALL = f"{DEMO}/all"
# The seeds demo:build saves a site for.
BUILT = ("showcase", "standard", "empty")
# Until the page is the document a visitor stays on: demo-theme.js opens the
# saved copy of an address with a query in its place before anything is drawn
# (``hqDemo.leaving``), and the load of the address can end before the copy's
# begins. An address with no query, or a query it holds no copy of, stays.
LANDED = "() => window.hqDemo?.leaving === false"


def is_demo(name: str) -> bool:
    return is_estate(name, DEMO)


def site(seed: str) -> Path:
    """Where demo:build saves ``seed``'s demo."""

    return Path(settings.BASE_DIR) / "var" / (DEMO if seed == "showcase" else f"{DEMO}-{seed}")


def demo_address(name: str) -> str:
    return estate_path(name, DEMO)


def demo_pages(asked: tuple[str, ...], seed: str) -> list[str]:
    """Each demo page ``asked`` names, ``demo/all`` spelled out, or
    AssertionError naming one the build saved no page for."""

    if seed not in BUILT:
        raise AssertionError(f"demo/: demo:build saves {', '.join(BUILT)}, not --seed {seed}")
    root = site(seed)
    if not (root / "index.html").is_file():
        raise AssertionError(f"demo/: no demo of {seed} at {root}: mise run demo:build {seed}")
    pages: list[str] = []
    for name in asked:
        if name == ALL:
            # A saved copy of a page with a query is asked at that address, as a visitor reaches it.
            copies = json.loads((root / "__fragments__" / "variants.json").read_text(encoding="utf-8"))["variants"]
            asked_at = {target: key for key, target in copies.items()}
            pages += (estate_name(asked_at.get(address, address), DEMO) for address in sample(root))
            continue
        path = urlsplit(demo_address(name)).path
        if not (root / path.lstrip("/") / "index.html").is_file():
            raise AssertionError(f"{name}: the {seed} demo saved no page at {path}")
        pages.append(name)
    return list(dict.fromkeys(pages))
