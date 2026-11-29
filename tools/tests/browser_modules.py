"""The browser gates' modules, for the guards that read every one of them."""

from pathlib import Path

import tools.browser
from hq.platform.core.tests import browser as shared

# The gate's package, and what it shares with HQ's own tests.
PACKAGES = (tools.browser, shared)


def browser_modules() -> dict[str, Path]:
    """Each module of the browser packages, by its dotted name: a package
    below one is one too, by its ``__init__``, which holds code as a module
    does (the catalog's gate, the probes' ``Check``). A package's own tests
    are none of them."""

    found = {}
    for package in PACKAGES:
        root = Path(package.__file__).resolve().parent
        for path in sorted(root.rglob("*.py")):
            parts = path.relative_to(root).with_suffix("").parts
            if path == root / "__init__.py" or parts[0] == "tests":
                continue
            found[".".join((package.__name__, *parts)).removesuffix(".__init__")] = path
    assert found, f"no browser module under {', '.join(p.__name__ for p in PACKAGES)}"
    return found
