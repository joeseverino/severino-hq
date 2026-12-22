"""audit:sdk-unused: each ``hq_sdk`` export no composed extension imports, as ``module.name``, so the
next trim of the SDK starts from the list (docs/Plugins.md).

An export is used when an extension's module imports it by name (``from hq_sdk.tables import Fact``),
reaches it as an attribute of an imported SDK module (``tables.Fact``), or names its dotted path in a
string (``mock.patch("hq_sdk.reads.today")``). The extensions are the set the host composes, as
``tools/dev/extension_set.py`` picks it for this checkout, and the host's own example, which the
plugin check runs on every change."""

import ast
import re
import sys
from collections.abc import Iterable
from pathlib import Path

from tools.dev.extension_set import ROOT, for_tree

PACKAGE = "hq_sdk"
EXAMPLE = ROOT / "examples" / "extension" / "src"
DOTTED = re.compile(rf"\b{PACKAGE}\.(\w+)\.(\w+)")


def exports(sdk: Path) -> set[str]:
    """Each name a module of the SDK lists in its ``__all__``, as ``module.name``."""

    found = set()
    for path in sorted(sdk.glob("*.py")):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "__all__" for t in node.targets):
                found |= {f"{path.stem}.{name}" for name in ast.literal_eval(node.value)}
    return found


def used(tree: ast.Module) -> set[str]:
    """Each SDK export one module reaches, as ``module.name``."""

    found: set[str] = set()
    # The local name each SDK module is bound to: ``from hq_sdk import ui``, ``import hq_sdk.ui as ui``.
    modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == PACKAGE:
            modules |= {alias.asname or alias.name: alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(f"{PACKAGE}."):
            found |= {f"{node.module.removeprefix(f'{PACKAGE}.')}.{alias.name}" for alias in node.names}
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(f"{PACKAGE}."):
                    modules[alias.asname or alias.name] = alias.name.removeprefix(f"{PACKAGE}.")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found |= {f"{module}.{name}" for module, name in DOTTED.findall(node.value)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and (module := modules.get(ast.unparse(node.value))):
            found.add(f"{module}.{node.attr}")
    return found


def imported(sources: Iterable[str]) -> set[str]:
    """Each SDK export any module under ``sources`` reaches."""

    return {
        name for source in sources for path in Path(source).rglob("*.py") for name in used(ast.parse(path.read_bytes()))
    }


def main() -> int:
    picked = for_tree(ROOT)
    print(picked.said, file=sys.stderr)
    if not picked.sources:
        print("audit:sdk-unused: no extension is composed, so every export would read as unused.", file=sys.stderr)
        return 1
    unused = sorted(exports(ROOT / PACKAGE) - imported((*picked.sources, str(EXAMPLE))))
    print("\n".join(unused))
    print(f"audit:sdk-unused: {PACKAGE} exports no composed extension imports: {len(unused)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
