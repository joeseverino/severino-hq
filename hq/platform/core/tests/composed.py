"""Which host tests a composed run holds beside its extensions' own: the classes that name a registry reader.

A registry reader is a public function that asks for nothing and answers a collection it gets, through
functions that answer collections too, from what is installed (``INSTALLED``). An extension adds to what one
answers, so a test that names one can answer differently beside it. Read from the source, so a new
registry joins by its signature and a new test by what it names. The Test job runs every host test.
"""

import ast
import functools
from collections.abc import Callable, Iterable
from pathlib import Path
from unittest import TestCase

from django.conf import settings

# Where the installed set enters HQ: its plugins, and Django's own registries of their apps, models and routes.
INSTALLED = frozenset({
    "hq.platform.application.plugins.installed_plugins",
    "hq.platform.application.plugins.installed_integrations",
    "django.apps.apps.get_app_configs",
    "django.apps.apps.get_models",
    "hq.platform.application.routes.resolver_in_force",
})  # fmt: skip
COLLECTIONS = {"dict", "frozenset", "list", "set", "tuple", "Iterable", "Iterator", "Mapping", "Sequence"}
# The share of the host's tests below which the rule is taken to have lost the registries.
LEAST = 0.05


@functools.cache
def _module(name: str) -> tuple[dict[str, ast.stmt], dict[str, str]]:
    """What a module of this tree defines at its top, and the dotted name each of its imports binds."""

    path = Path(settings.BASE_DIR, *name.split("."))
    here = name.split(".") if path.is_dir() else name.split(".")[:-1]
    path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
    defined: dict[str, ast.stmt] = {}
    bound: dict[str, str] = {}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if path.is_file() else ():
        if isinstance(node, ast.ImportFrom):
            source = [*(here[: len(here) - node.level + 1] if node.level else []), *filter(None, [node.module])]
            bound |= {each.asname or each.name: ".".join([*source, each.name]) for each in node.names}
        elif isinstance(node, ast.Module):
            for each in node.body:
                targets = each.targets if isinstance(each, ast.Assign) else [getattr(each, "target", None)]
                names = [target.id for target in targets if isinstance(target, ast.Name)]
                defined |= dict.fromkeys(names or filter(None, [getattr(each, "name", None)]), each)
    return defined, bound


def _defined(name: str) -> ast.stmt | None:
    module, _, own = name.rpartition(".")
    return _module(module)[0].get(own)


def _dotted(node: ast.AST | None, module: str) -> str:
    """The dotted name an expression in ``module`` reads, as its import binds it, or none."""

    if isinstance(node, ast.Attribute):
        return f"{held}.{node.attr}" if (held := _dotted(node.value, module)) else ""
    if not isinstance(node, ast.Name):
        return ""
    defined, bound = _module(module)
    return bound.get(node.id) or (f"{module}.{node.id}" if node.id in defined else "")


def _collects(said: ast.expr | None, module: str) -> bool:
    """Whether an annotation is a collection, or a class whose every field is one, as the integration graph is."""

    if isinstance(said, ast.Subscript):
        # A context manager is annotated an iterator of nothing.
        return isinstance(said.value, ast.Name) and said.value.id in COLLECTIONS and ast.unparse(said.slice) != "None"
    known = _defined(_dotted(said, module))
    fields = [each for each in known.body if isinstance(each, ast.AnnAssign)] if isinstance(known, ast.ClassDef) else []
    return bool(fields) and all(_collects(each.annotation, module) for each in fields)


def _names(node: ast.AST, home: str) -> set[str]:
    """Each dotted name ``node`` reads, written in the module that defines ``home``."""

    return {_dotted(each, home.rpartition(".")[0]) for each in ast.walk(node)}


@functools.cache
def _answers_a_collection(name: str) -> bool:
    known = _defined(name)
    return isinstance(known, ast.FunctionDef) and _collects(known.returns, name.rpartition(".")[0])


def _reaches(start: set[str], through: Callable[[str], bool], found: Callable[[str], bool]) -> bool:
    """Whether one of ``start`` is a name ``found`` holds of, or reads one by what it reads ``through``."""

    seen: set[str] = set()
    ahead = start
    while ahead:
        if any(map(found, ahead)):
            return True
        seen |= ahead
        ahead = {name for each in filter(through, ahead) for name in _names(_defined(each), each)} - seen
    return False


@functools.cache
def reads_a_registry(name: str) -> bool:
    if name in INSTALLED or not _answers_a_collection(name) or name.rpartition(".")[2].startswith("_"):
        return name in INSTALLED
    asks = _defined(name).args
    needs = len(asks.posonlyargs + asks.args) > len(asks.defaults) or None in asks.kw_defaults
    return not needs and _reaches({name}, _answers_a_collection, INSTALLED.__contains__)


def _test_support(name: str) -> bool:
    return (".tests." in name or name.rpartition(".")[0].endswith("testing")) and _defined(name) is not None


@functools.cache
def goes_over_a_registry(name: str) -> bool:
    """Whether a test class names a reader itself, in a base or in the test support it calls, and is not set up,
    itself or by that support, as the host alone. One this tree does not define, such as a module that failed to
    load, is held."""

    if (known := _defined(name)) is None:
        return True
    setup = {
        read
        for each in known.body
        if isinstance(each, ast.FunctionDef) and each.name.startswith("setUp")
        for read in _names(each, name)
    }
    alone = _reaches(setup, _test_support, lambda read: read.endswith(".host_only"))
    return not alone and _reaches({name}, _test_support, reads_a_registry)


def beside_extensions(tests: Iterable[TestCase]) -> list[TestCase]:
    """The host tests a composed run holds, said in one line; refused when they are too few to be believed."""

    every = list(tests)
    held = [test for test in every if goes_over_a_registry(f"{type(test).__module__}.{type(test).__qualname__}")]
    said = f"{len(held)} of {len(every)} host tests name a registry reader (hq/platform/core/tests/composed.py)"
    if len(held) < LEAST * len(every):
        raise RuntimeError(f"Only {said}: the rule has lost the registries.")
    print(f"Composed with extensions: {said}; the Test job runs them all.")
    return held
