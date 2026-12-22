"""What the bridge contract states of a value the worker sends or checks, read
from the contract its image ships, as ``controller/api/contract.go`` reads it.

HQ emits the contract and holds each report to it, so a bound has one
declaration. A module binds what it reads as it loads: a worker whose contract
does not state one does not start.
"""

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

PATH = Path(__file__).resolve().parents[1] / "controller" / "api" / "hq-controller.openapi.json"


@cache
def _schemas() -> dict[str, Any]:
    schemas: dict[str, Any] = json.loads(PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    return schemas


def _keyword[T: (int, str)](kind: type[T], schema: str, path: tuple[str, ...]) -> T:
    """The keyword at a path of keys under a component schema."""
    node: Any = _schemas().get(schema)
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    if type(node) is not kind or not node:
        raise RuntimeError(f"the bridge contract states no {'.'.join((schema, *path))}")
    return node


def limit(schema: str, *path: str) -> int:
    """A positive integer, such as a ``maxLength``."""
    return _keyword(int, schema, path)


def word(schema: str, *path: str) -> str:
    """A text, such as a ``const``."""
    return _keyword(str, schema, path)


def pattern(schema: str, *path: str) -> re.Pattern[str]:
    return re.compile(word(schema, *path, "pattern"))
