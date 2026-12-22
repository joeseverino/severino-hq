"""Conservative AST classifications for graph similarity, not a policy proof."""

from __future__ import annotations

import ast
import json
import math
import re
import shlex
import subprocess
from collections import defaultdict
from functools import cache, cached_property
from itertools import combinations, pairwise
from operator import eq
from pathlib import Path
from typing import Any, NamedTuple

# The modules that declare a resource's contract, each read from this checkout.
CONTRACTS = ("hq/platform/application/integration_specs.py", "hq/platform/application/search_contracts.py")
_CHECKOUT = Path(__file__).resolve().parents[2]


@cache
def contract_classes():
    """Each frozen dataclass the contract modules declare, by its dotted name,
    with the names of the classmethods it declares."""

    classes = {}
    for path in CONTRACTS:
        module = path.removesuffix(".py").replace("/", ".")
        for node in ast.parse((_CHECKOUT / path).read_text()).body:
            if isinstance(node, ast.ClassDef) and any(map(frozen_dataclass, node.decorator_list)):
                classes[f"{module}.{node.name}"] = frozenset(
                    method.name
                    for method in node.body
                    if isinstance(method, ast.FunctionDef)
                    and any(isinstance(d, ast.Name) and d.id == "classmethod" for d in method.decorator_list)
                )
    return classes


def frozen_dataclass(decorator):
    """Whether a class decorator is ``@dataclass(frozen=True, ...)``."""

    return (
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Name)
        and decorator.func.id == "dataclass"
        and any(
            k.arg == "frozen" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in decorator.keywords
        )
    )


def constructor_bindings(root, tree, path, *, follow=True):
    """Each name the module binds to a constructor, mapped to the classmethods
    it offers; nothing when the module binds a constructor's name a second
    way, since a call of it could then run anything.

    A constructor is a contract's frozen dataclass, or a class built on
    constructors alone that adds only instance methods, so constructing it is
    still its bases' work: one the module defines, or one it imports from a
    module of the checkout that defines it so."""

    imported = imported_names(tree, path)
    bound = {}
    for name, target in imported.items():
        offered = contract_classes().get(target)
        if offered is None and follow:
            offered = imported_constructor(root, target)
        if offered is not None:
            bound[name] = offered
    defined = set()
    for node in tree.body:
        if (
            isinstance(node, ast.ClassDef)
            and node.name not in imported | bound
            and adds_only_instance_methods(node)
            and node.bases
            and all(isinstance(base, ast.Name) and base.id in bound for base in node.bases)
        ):
            methods = {item.name for item in node.body if isinstance(item, ast.FunctionDef)}
            bound[node.name] = (
                frozenset().union(*(bound[base.id] for base in node.bases if isinstance(base, ast.Name))) - methods
            )
            defined.add(id(node))
    if any(rebinds(node, bound) for node in ast.walk(tree) if id(node) not in defined):
        return {}
    return bound


def imported_constructor(root, dotted):
    """The classmethods of the constructor a module of the checkout defines
    under ``dotted``, or None when it defines none."""

    module, _, name = dotted.rpartition(".")
    source = root / Path(*module.split(".")).with_suffix(".py")
    if not module or not source.is_file():
        return None
    path = str(source.relative_to(root))
    return constructor_bindings(root, ast.parse(source.read_text()), path, follow=False).get(name)


def adds_only_instance_methods(node):
    """Whether a class has no decorator or keyword, and its body is only a
    docstring and methods, none a dunder or decorated past ``override``."""

    return (
        not node.decorator_list
        and not node.keywords
        and all(
            (isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, str))
            or (
                isinstance(item, ast.FunctionDef)
                and not item.name.startswith("__")
                and all(isinstance(d, ast.Name) and d.id == "override" for d in item.decorator_list)
            )
            for item in node.body
        )
    )


def imported_names(tree, path):
    """Each name a top-level ``from`` import binds, mapped to the dotted name
    it imports, a relative one resolved against the module's own package."""

    package = list(Path(path).with_suffix("").parts[:-1])
    bindings: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            prefix = ".".join(package[: len(package) - node.level + 1]) if node.level else ""
            imported = ".".join(p for p in (prefix, node.module) if p)
            bindings |= {alias.asname or alias.name: f"{imported}.{alias.name}" for alias in node.names}
    return bindings


def rebinds(node, names):
    """Whether ``node`` binds one of ``names`` by assignment, definition or a
    plain import."""

    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Store) and node.id in names
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
        return node.name in names
    if isinstance(node, ast.Import):
        return any((alias.asname or alias.name.split(".")[0]) in names for alias in node.names)
    return False


def metadata(root: Path, path: str, name: str) -> bool:
    """Whether the module's one top-level function ``name`` takes nothing,
    is undecorated, and only returns a literal built through a constructor."""

    tree = ast.parse((root / path).read_text())
    function = sole_function(tree, name)
    if function is None or takes_anything(function) or len(function.body) != 1:
        return False
    returned = function.body[0]
    if not isinstance(returned, ast.Return):
        return False
    declaration = Declaration(constructor_bindings(root, tree, path))
    return declaration.literal(returned.value) and bool(declaration.constructors)


def sole_function(tree, name):
    """The module's top-level function ``name`` when exactly one is defined."""

    candidates = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    return candidates[0] if len(candidates) == 1 else None


def takes_anything(function):
    """Whether a function has any parameter or decorator, either of which can
    hand it a value computed at runtime."""

    args = function.args
    return bool(
        args.posonlyargs or args.args or args.kwonlyargs or args.vararg or args.kwarg or function.decorator_list
    )


class Declaration:
    """Reads an expression as a declaration: only constants, names, attributes
    of names, tuples, and calls of a constructor or one of its classmethods,
    each as ``constructor_bindings`` binds them, with arguments of the same kind, noting each constructor it calls."""

    def __init__(self, bindings):
        self.bindings = bindings
        self.constructors = []

    def literal(self, node):
        if isinstance(node, (ast.Constant, ast.Name)):
            return True
        if isinstance(node, ast.Attribute):
            return isinstance(node.value, (ast.Name, ast.Attribute)) and self.literal(node.value)
        if isinstance(node, ast.Tuple):
            return all(self.literal(child) for child in node.elts)
        if isinstance(node, ast.Call):
            return self.constructor_call(node)
        return False

    def constructor_call(self, node):
        func = node.func
        if isinstance(func, ast.Name):
            declares = func.id in self.bindings
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            declares = func.attr in self.bindings.get(func.value.id, ())
        else:
            declares = False
        if not declares:
            return False
        self.constructors.append(func)
        return all(self.literal(child) for child in node.args) and all(
            k.arg is not None and self.literal(k.value) for k in node.keywords
        )


class Classifier:
    def __init__(self, root: Path, inspector: Path):
        self.root = root.resolve()
        self.inspector = inspector
        self.cache: dict[str, Any] = {}

    def source(self, path):
        resolved = (self.root / path).resolve()
        if not resolved.is_relative_to(self.root) or not resolved.is_file():
            raise ValueError(f"missing/outside source: {path}")
        return resolved

    def go(self, path):
        source = self.source(path)
        if path not in self.cache:
            try:
                inspected = subprocess.run(
                    [str(self.inspector), str(source)], capture_output=True, text=True, check=True
                )
            except subprocess.CalledProcessError as failed:
                # Why it failed travels with the error, never past it to the run's stderr.
                failed.add_note(failed.stderr.strip())
                raise
            self.cache[path] = json.loads(inspected.stdout)
        return self.cache[path]

    @cached_property
    def tracked_files(self):
        # One git ls-files for the run, not one git process per path.
        listed = subprocess.check_output(["git", "ls-files", "-z"], cwd=self.root)
        return frozenset(name.decode() for name in listed.split(b"\0") if name)

    def tracked(self, path):
        if str(path.relative_to(self.root)) not in self.tracked_files:
            raise ValueError(f"not tracked: {path}")

    @cache  # noqa: B019 - one classifier per run, and a path's provenance does not change within it
    def generated(self, path):
        if not self.go(path)["Generated"]:
            return False
        source = self.source(path)
        self.tracked(source)
        return self.generator_matches(source)

    def generator_matches(self, source):
        """Whether a tracked oapi-codegen directive beside ``source`` declares
        it as its output, every file that directive names tracked."""

        return any(
            self.declared_output(adjacent.parent, *words[4:]) == source for adjacent, words in self.codegen(source)
        )

    def codegen(self, source):
        """Each oapi-codegen directive in a tracked Go file beside ``source``,
        split into its words, with the file it is in."""

        for adjacent in source.parent.glob("*.go"):
            if adjacent == source:
                continue
            self.tracked(adjacent)
            for directive in self.go(str(adjacent.relative_to(self.root)))["Directives"] or []:
                words = shlex.split(directive)
                if len(words) == 6 and words[:4] == ["go", "tool", "oapi-codegen", "-config"]:
                    yield adjacent, words

    def declared_output(self, directory, config_name, schema_name):
        """The file a generator config declares as its output, or None, once
        the config and schema are tracked files inside the checkout."""

        config = (directory / config_name).resolve()
        for item in (config, (directory / schema_name).resolve()):
            if not item.is_relative_to(self.root) or not item.is_file():
                raise ValueError("missing/outside generator provenance")
            self.tracked(item)
        # Only the simple YAML scalar output supported by the actual configs;
        # ambiguous/duplicate/nested declarations fail closed.
        outputs = re.findall(r"^output: ([^\s#\"']+)$", config.read_text(), re.MULTILINE)
        return (directory / outputs[0]).resolve() if len(outputs) == 1 else None

    def pair(self, a, b):
        """Why a near pair of units is no duplicate, or None when it is one."""

        self.source(a.path)
        self.source(b.path)
        if a.path.endswith(".go") and b.path.endswith(".go"):
            return self.go_pair(a.path, a.name, b.path, b.name)
        if a.path.endswith(".py") and b.path.endswith(".py"):
            if metadata(self.root, a.path, a.name) and metadata(self.root, b.path, b.name):
                return "immutable metadata constructor declarations (no arguments/control/computed calls)"
            x = projection(self.root, a)
            y = projection(self.root, b)
            if x and y and not x & y:
                return "dict projections over disjoint keys"
        return None

    def go_pair(self, a, a_name, b, b_name):
        one, other = self.go(a), self.go(b)
        if not one["Functions"].get(a_name) or not other["Functions"].get(b_name):
            raise ValueError("graph symbol absent from parsed Go source")
        if self.generated(a) and self.generated(b):
            return "generated provenance (adjacent tracked directive/config/schema; regeneration gate required)"
        x = one["Wrappers"].get(a_name)
        y = other["Wrappers"].get(b_name)
        if (
            x
            and y
            and x["Producer"] != y["Producer"]
            and x["ProducerSignature"] != y["ProducerSignature"]
            and x["Signature"] != y["Signature"]
            and x["Forward"] == y["Forward"]
        ):
            return "typed delegation (distinct local string/error producer signatures; identical forward)"
        # Both sides already share their logic: each body is one call of the same function.
        if (
            a == b
            and one["Delegations"].get(a_name)
            and one["Delegations"].get(a_name) == other["Delegations"].get(b_name)
        ):
            return "delegation to one shared same-file function"
        x = one["Tables"].get(a_name)
        y = other["Tables"].get(b_name)
        if x and y and x["Return"] == y["Return"] and x["Cases"] and not set(x["Cases"]) & set(y["Cases"]):
            return "switch tables over disjoint cases"
        return None


def projection(root: Path, unit) -> frozenset[str] | None:
    """The keys of a function that only returns a dict literal with string
    keys, or None. Two such projections over different keys share only the
    literal's shape."""

    tree = ast.parse((root / unit.path).read_text())
    scopes = (
        [tree] if not unit.owner else [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == unit.owner]
    )
    candidates = [
        n
        for scope in scopes
        for n in scope.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == unit.name
    ]
    if len(candidates) != 1:
        return None
    body = candidates[0].body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Return) or not isinstance(body[0].value, ast.Dict):
        return None
    keys = body[0].value.keys
    names = [key.value for key in keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
    return frozenset(names) if names and len(names) == len(keys) else None


COLUMNS = ["f.file_path", "f.name", "f.parent_class", "f.fp", "f.start_line", "f.end_line"]
SLOTS = 64
# A pair is near when this share of its MinHash slots agree. The graph draws
# SIMILAR_TO only at 0.95, where every pair outside tests is generated code;
# 0.85 is where the pairs a reader finds by hand appear and the shapes that
# are not duplicates can still be named.
THRESHOLD = 0.85


class Unit(NamedTuple):
    path: str
    name: str
    owner: str
    slots: tuple[str, ...]
    lines: range

    def label(self) -> str:
        return f"{self.path}::{self.owner + '.' if self.owner else ''}{self.name}"

    def encloses(self, other: Unit) -> bool:
        """Whether other is defined inside this unit, whose fingerprint then reads other's body too."""

        return (
            self.path == other.path
            and self.lines != other.lines
            and other.lines.start in self.lines
            and other.lines.stop - 1 in self.lines
        )


def fingerprints(pages):
    """The fingerprinted functions of one query, from every page of its answer,
    refused unless the pages are whole: a partial answer would read as fewer
    duplicates than there are."""

    units = [unit for row in whole_rows(pages) if (unit := fingerprinted(row))]
    if not units:
        raise ValueError("graph holds no fingerprinted function: the index is empty")
    return units


def whole_rows(pages):
    """Every row of the answer, once its pages agree on one exact total, the
    last says nothing more follows, and the rows add up to it."""

    rows, total = [], None
    for answer in map(page_answer, pages):
        if answer.get("total_relation") != "eq" or total not in (None, answer.get("total")):
            raise ValueError("graph total is not exact")
        total = answer["total"]
        rows += answer["rows"]
    if total is None or (pages[-1] and json.loads(pages[-1]["content"][0]["text"]).get("has_more")):
        raise ValueError("graph answer is not whole")
    if len(rows) != total:
        raise ValueError("graph row count mismatch")
    return rows


def page_answer(payload):
    """One page's answer, refused when the query failed or answered other columns."""

    if payload.get("isError"):
        raise ValueError("graph query failed")
    answer = json.loads(payload["content"][0]["text"])
    if answer.get("columns") != COLUMNS:
        raise ValueError("unexpected graph columns")
    return answer


def fingerprinted(row):
    """The unit a well-formed row names, or None for a body the graph left
    too small to compare without a fingerprint."""

    if len(row) != 6 or not all(isinstance(cell, str) for cell in row) or not row[0] or not row[1]:
        raise ValueError("malformed function row")
    path, name, owner, fp, start, end = row
    if not (start.isdigit() and end.isdigit() and int(start) <= int(end)):
        raise ValueError("malformed function lines")
    if not fp:
        return None
    # 64 slots of 8 hex digits; the query answers all but the last digit,
    # so the last slot compares on its first seven, as the graph's own
    # SIMILAR_TO scores agree.
    if not re.fullmatch(f"[0-9a-f]{{{SLOTS * 8 - 1},{SLOTS * 8}}}", fp):
        raise ValueError("malformed fingerprint")
    slots = tuple(fp[i : i + 8] for i in range(0, SLOTS * 8, 8))
    return Unit(path, name, owner.rsplit(".", 1)[-1], slots, range(int(start), int(end) + 1))


def near_pairs(units):
    """Each pair of same-language units whose fingerprints agree on THRESHOLD
    of their slots. Agreeing on 55 of 64 slots leaves at most 9 that differ,
    so cut into 10 bands, every such pair matches whole on at least one band:
    banding finds every such pair, never a sample of them, and wide bands
    leave few candidates to compare. A unit and one defined inside it never
    pair: the graph reads the inner body into both fingerprints."""

    agreeing = THRESHOLD * SLOTS
    bands = SLOTS - math.ceil(agreeing) + 1
    edges = [SLOTS * band // bands for band in range(bands + 1)]
    # Only units of one language pair, so the language is part of the bucket.
    buckets = defaultdict(list)
    for index, unit in enumerate(units):
        language = Path(unit.path).suffix
        for band, (start, end) in enumerate(pairwise(edges)):
            buckets[(language, band, unit.slots[start:end])].append(index)
    seen = set()
    for members in buckets.values():
        for i, j in combinations(members, 2):
            if (i, j) in seen:
                continue
            seen.add((i, j))
            a, b = units[i], units[j]
            if a.encloses(b) or b.encloses(a):
                continue
            if sum(map(eq, a.slots, b.slots, strict=True)) >= agreeing:
                yield a, b


TEST = re.compile(r"(^|/)(test_[^/]*|tests|[^/]*_tests)\.py$|(^|/)tests/|_test\.go$")


def is_test(unit):
    return bool(TEST.search(unit.path)) or (unit.path.endswith(".py") and unit.name.startswith("test_"))


def similar_pairs(root: Path, inspector: Path, pages: list[dict]) -> dict[str, str | None]:
    """Every near-duplicate pair outside tests, as its baseline line, with the
    classification that explains it, or None for a pair none explains."""

    classifier = Classifier(root, inspector)
    pairs: dict[str, str | None] = {}
    for a, b in near_pairs([unit for unit in fingerprints(pages) if not is_test(unit)]):
        line = "similar " + " <> ".join(sorted((a.label(), b.label())))
        reason = classifier.pair(a, b)
        # Two units can share a label; the line is explained only when each is.
        pairs[line] = reason if pairs.get(line, reason) else None
    return dict(sorted(pairs.items()))
