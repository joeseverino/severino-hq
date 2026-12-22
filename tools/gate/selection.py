"""What fast selects from a change: the test modules it reaches through
imports and the routes and paths modules name (docs/Development.md, What
`fast` runs)."""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import subprocess
import sys
from collections.abc import Container, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import grimp

from tests.mise_tasks import run_files
from tools.gate import chain, ran
from tools.gate.names import Edit, at_base, changes, module_name, name_reach, outlines
from tools.task import RefError, names

# Never part of the Django suite: other languages and vendored trees.
SKIP_PARTS = {"node_modules", "controller", ".venv", "staticfiles"}
# The module every test that reads the tasks goes through; a change to a task
# definition, or to a file a task runs, reaches those tests as a change to it would.
TASK_READER = "tests.mise_tasks"
# How many importers away from a changed module a test is still selected
# through any import, one a function or a lazy import makes as it runs among
# them: one that imports it, or imports a module that does. Further out such a
# walk reaches most of the tree, through the cycle those imports close in the
# shared layers. The imports a module makes as it loads are followed all the
# way (``loaded``).
REACH = 2


def defines_tasks(path: str) -> bool:
    """A file mise reads this checkout's tasks from (mise.toml, or one in
    mise-tasks/, mise's default task directory), or one a task's run names,
    which the tests that read the tasks read with it."""

    return path == "mise.toml" or path.startswith("mise-tasks/") or path in run_files()


def python_files() -> list[Path]:
    found = set(names("ls-files", "--cached", "--others", "--exclude-standard", "*.py", root=chain.ROOT))
    return sorted(Path(f) for f in found if (chain.ROOT / f).exists() and not SKIP_PARTS & set(Path(f).parts))


def is_test(path: Path) -> bool:
    """A test module the suite discovers: every parent directory is a package.

    A test outside one (the structural bar's) belongs to its own gate.
    """

    return (
        path.suffix == ".py"
        and path.name != "__init__.py"
        and path.name.startswith("test")
        and all((chain.ROOT / parent / "__init__.py").exists() for parent in path.parents if parent != Path())
    )


def packages(module: str, modules: set[str]) -> set[str]:
    """The module and the package __init__ files above it, which importing it also runs."""

    pieces = module.split(".")
    return {".".join(pieces[:n]) for n in range(1, len(pieces) + 1)} & modules


def importers(files: list[Path]) -> dict[str, set[str]]:
    """module -> modules that import it, read once per tree and file list, so
    the tests that map many changes read the tree once."""

    return _importers(chain.ROOT, tuple(files))


@functools.cache
def _importers(root: Path, files: tuple[Path, ...]) -> dict[str, set[str]]:
    """Ruff's import graph, which reads a test's dotted strings (mock targets)
    as imports too. A string outside a test is a late-bound reference, such
    as a domain's declaration naming its urlconf: followed, the registry
    would reach every app and every change would select the whole suite."""

    modules = {module_name(p) for p in files}
    reverse: dict[str, set[str]] = {m: set() for m in modules}
    tests = [p for p in files if is_test(p)]
    # Ruff shortens a string that names an attribute (a mock target) down to
    # --min-dots dots, so at 1 `package.module.attribute` reaches its module.
    strings = import_graph(tests, "--detect-string-imports", "--min-dots", "1")
    for graph in (import_graph(list(files)), strings):
        for source, targets in graph.items():
            me = module_name(Path(source))
            for target in targets:
                for module in packages(module_name(Path(target)), modules) - {me}:
                    reverse[module].add(me)
    return reverse


def loaded(files: list[Path]) -> dict[str, set[str]]:
    """module -> modules that import it as they load, read once per tree and file list."""

    return _loaded(chain.ROOT, tuple(files))


@functools.cache
def _loaded(root: Path, files: tuple[Path, ...]) -> dict[str, set[str]]:
    """grimp's graph of the packages ``files`` lie in (import-linter's), held to the imports that run as
    the importing module loads (``load_lines``): at its top level, in a class body or a block there, never in a
    function or under TYPE_CHECKING, and a ``lazy`` one only when the module reads its name as it loads. Every test that loads a module runs them, so the walk
    along them goes all the way. A module's import also runs the package ``__init__`` files above it."""

    modules = {module_name(p) for p in files}
    graph = grimp_graph(root, files)
    reverse: dict[str, set[str]] = {m: set() for m in modules}
    paths = {module_name(p): p for p in files}
    for importer in graph.modules & paths.keys():
        lines = load_lines(ast.parse((root / paths[importer]).read_text(encoding="utf-8")))
        for imported in graph.find_modules_directly_imported_by(importer):
            details = graph.get_import_details(importer=importer, imported=imported)
            if any(d["line_number"] in lines for d in details):
                for module in packages(imported, modules) - {importer}:
                    reverse[module].add(importer)
    return reverse


@functools.cache
def grimp_graph(root: Path, files: tuple[Path, ...]) -> grimp.ImportGraph:
    """grimp's graph of every import, in a function or ``lazy`` too, of the packages ``files`` lie in."""

    tops = sorted({p.parts[0] for p in files if len(p.parts) > 1 and (root / p.parts[0] / "__init__.py").is_file()})
    return grimp.build_graph(*tops, cache_dir=None)


def starting(files: list[Path]) -> set[str]:
    """The modules starting HQ loads, read once per tree and file list."""

    return _starting(chain.ROOT, tuple(files))


@functools.cache
def _starting(root: Path, files: tuple[Path, ...]) -> set[str]:
    """What a process loads as Django starts: the settings (the module that names ``ROOT_URLCONF``) and the
    modules they name by a dotted string, the module the web process starts from (one that calls
    ``WEB_STARTS``), each app config's module, its app's models and every import its ``ready()`` makes, and
    all those import as they load (``_loaded``), all the way. Imports are read as written, so the set holds
    what a process that makes every import lazy (``hq/config/imports.py``) loads. A URL module loads on a first
    request, never at start, and the imports a function the settings call makes are not followed."""

    paths = {module_name(p): p for p in files}
    roots: set[str] = set()
    for module, path in paths.items():
        text = (root / path).read_text(encoding="utf-8")
        if path.name != "apps.py" and not any(word in text for word in (ROOT_URLCONF, *WEB_STARTS)):
            continue
        tree = ast.parse(text)
        urlconf = {
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and any(isinstance(target, ast.Name) and target.id == ROOT_URLCONF for target in node.targets)
        }
        if urlconf:
            urls = urlconf | {route.urls for route in routes(root, files)}
            named = import_graph([path], "--detect-string-imports", "--min-dots", "1").values()
            roots |= {module} | {module_name(Path(target)) for targets in named for target in targets} - urls
        if any(isinstance(n, ast.Call) and call_name(n.func) in WEB_STARTS for n in ast.walk(tree)):
            roots.add(module)
        if path.name == "apps.py" and module in grimp_graph(root, files).modules:
            configs = {f"{name.replace('/', '.')}.models" for name in app_configs(tree)}
            roots |= {module} | configs | readied(module, tree, root, files)
    forward: dict[str, set[str]] = {}
    for imported, importers in _loaded(root, files).items():
        for importer in importers:
            forward.setdefault(importer, set()).add(imported)
    return import_reach({package for name in roots for package in packages(name, set(paths))}, forward, None)


def readied(module: str, tree: ast.Module, root: Path, files: tuple[Path, ...]) -> set[str]:
    """The modules an app config's ``ready()`` imports, ``lazy`` or in a function too: ``ready()`` runs them
    as Django starts."""

    graph = grimp_graph(root, files)
    lines = {
        node.lineno
        for config in tree.body
        if isinstance(config, ast.ClassDef)
        for ready in config.body
        if isinstance(ready, ast.FunctionDef) and ready.name == "ready"
        for node in ast.walk(ready)
        if isinstance(node, ast.Import | ast.ImportFrom)
    }
    return {
        imported
        for imported in graph.find_modules_directly_imported_by(module)
        if any(d["line_number"] in lines for d in graph.get_import_details(importer=module, imported=imported))
    }


def load_lines(tree: ast.Module) -> set[int]:
    """The lines of the import statements a module runs as it loads (``_loaded``): each eager one, and each
    ``lazy`` one whose name a statement reads as the module loads, which loads its module then."""

    found: set[int] = set()
    deferred: dict[int, set[str]] = {}
    reads: set[str] = set()
    blocks = [tree.body]
    while blocks:
        for node in blocks.pop():
            if isinstance(node, ast.Import | ast.ImportFrom):
                if node.is_lazy:
                    deferred[node.lineno] = {bound_name(alias, node) for alias in node.names}
                else:
                    found.add(node.lineno)
            elif isinstance(node, ast.If):
                if "TYPE_CHECKING" not in ast.unparse(node.test):
                    blocks.append(node.body)
                blocks.append(node.orelse)
                reads |= read_at_load(node.test)
            elif isinstance(node, ast.Try | ast.TryStar):
                blocks += [node.body, node.orelse, node.finalbody, *(handler.body for handler in node.handlers)]
            elif isinstance(node, ast.With | ast.ClassDef):
                blocks.append(node.body)
                heads = (
                    node.items if isinstance(node, ast.With) else [*node.bases, *node.keywords, *node.decorator_list]
                )
                reads |= {name for head in heads for name in read_at_load(head)}
            else:
                reads |= read_at_load(node)
    return found | {line for line, bound in deferred.items() if bound & reads}


def bound_name(alias: ast.alias, node: ast.Import | ast.ImportFrom) -> str:
    """The name an import binds: ``import a.b`` binds ``a``."""

    return alias.asname or (alias.name.partition(".")[0] if isinstance(node, ast.Import) else alias.name)


def read_at_load(node: ast.AST) -> set[str]:
    """The names a statement or expression reads as it runs: a function's decorators and defaults, never its
    body or a lambda's, and an annotation never, which Python evaluates only when it is asked for."""

    found: set[str] = set()
    pending = [node]
    while pending:
        here = pending.pop()
        if isinstance(here, ast.Name) and isinstance(here.ctx, ast.Load):
            found.add(here.id)
        elif isinstance(here, ast.FunctionDef | ast.AsyncFunctionDef):
            pending += [*here.decorator_list, *here.args.defaults, *(d for d in here.args.kw_defaults if d)]
        elif isinstance(here, ast.Lambda):
            pending += [*here.args.defaults, *(d for d in here.args.kw_defaults if d)]
        elif isinstance(here, ast.ClassDef):
            pending += [*here.bases, *here.keywords, *here.decorator_list, *here.body]
        elif isinstance(here, ast.AnnAssign):
            pending += [here.target, *([here.value] if here.value else [])]
        else:
            pending += ast.iter_child_nodes(here)
    return found


def import_graph(files: list[Path], *flags: str) -> dict[str, list[str]]:
    """Each file and the files of this tree it imports, as `ruff analyze graph` reads them."""

    if not files:
        return {}
    found = subprocess.run(
        [sys.executable, "-m", "ruff", "analyze", "graph", "--quiet", *flags, *map(str, files)],
        cwd=chain.ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(found.stdout)


def django_apps(files: list[Path] | None = None) -> dict[str, str]:
    """Actual AppConfig source prefixes mapped to their stable Django labels."""

    apps: dict[str, str] = {}
    for path in python_files() if files is None else files:
        if path.name == "apps.py" and path.parts[0] == "hq":
            apps.update(app_configs(ast.parse((chain.ROOT / path).read_text(encoding="utf-8"))))
    return apps


def app_configs(tree: ast.Module) -> dict[str, str]:
    """Each class in a module that names an app: its name as a source prefix,
    mapped to its label, or to its name's last part without one."""

    found: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        values = string_attributes(node)
        if name := values.get("name"):
            found[name.replace(".", "/")] = values.get("label", name.rsplit(".", 1)[-1])
    return found


def string_attributes(node: ast.ClassDef) -> dict[str, str]:
    """The class's attributes assigned a string literal, by name."""

    return {
        target.id: assignment.value.value
        for assignment in node.body
        if isinstance(assignment, ast.Assign)
        and isinstance(assignment.value, ast.Constant)
        and isinstance(assignment.value.value, str)
        for target in assignment.targets
        if isinstance(target, ast.Name)
    }


def affected(
    changed: list[str], deleted: list[str], files: list[Path], base: str
) -> tuple[set[str], set[str], set[str]]:
    """(modules the change reaches, the apps whose models it reaches, the walks that alone hold what it edits).

    It reaches the modules that refer to what it changed (``reached``), those that name a file it touched,
    and those that name a route whose view it reaches, by its name or its path: a test that drives a view
    through the client imports its models, never its views.
    """

    paths = [*changed, *deleted]
    started = seeds(paths)
    every = routes(chain.ROOT, tuple(files))
    names, loading, held = reached(started, changed, deleted, files, base, {route.urls for route in every})
    # A route name gone since the base reaches what still reverses it: a template as a change to it would, and a
    # module with what imports it, one hop out, as a module that names a changed file does.
    gone = gone_routes(changed, deleted, every, base)
    drawn = [*paths, *spelling(gone, chain.ROOT)]
    read = reading(drawn, files)
    index = named(chain.ROOT, tuple(files))
    shown = [path for path in rendering(drawn) if not path.endswith(".py")]
    # A module that names a page a change reaches reaches the routes of the views in it that name the page.
    readers = {
        module_name(Path(path)): path for parts in (Path(p).parts for p in shown) for path in Naming(index).file(parts)
    }
    hit = {
        route
        for route in every
        if route.urls in started
        or route.view in loading
        or (route.definition in names.get(route.view, ()) if route.definition else bool(names.get(route.view)))
        or (route.view in read and route.view not in readers)
        or (route.view in readers and route.definition in defined_naming(readers[route.view], tuple(shown)))
    }
    near = set(names) | loading | read
    by_name = {path for route in hit for path in Naming(index)((route.name,))}
    callers = {module_name(Path(path)) for name in gone for path in Naming(index)((name,))}
    by_path = {path for parts, paths in requested(index, every).items() if parts in hit for path in paths}
    touched = {label for prefix, label in django_apps(files).items() if f"{prefix.replace('/', '.')}.models" in near}
    timed = tagged(files, STARTUP) if started and started & starting(files) else set()
    reversing = import_reach(callers, importers(files), 1)
    return near | timed | reversing | {module_name(Path(path)) for path in by_name | by_path}, touched, held


def tagged(files: list[Path], tag: str) -> set[str]:
    """The test modules that hold a test whose first tag is ``tag``."""

    return {
        module_name(path)
        for path in files
        if is_test(path) and f'@tag("{tag}"' in (chain.ROOT / path).read_text(encoding="utf-8")
    }


def walks(files: list[Path]) -> dict[str, bool]:
    """Each test module that holds a walk, and whether it holds nothing else."""

    def walk(node: ast.stmt) -> bool:
        return any(ast.unparse(each) == f"tag('{WALK}')" for each in getattr(node, "decorator_list", ()))

    marked = tagged(files, WALK)
    found = {}
    for path in (path for path in files if module_name(path) in marked):
        classes = [
            n for n in ast.parse((chain.ROOT / path).read_text(encoding="utf-8")).body if isinstance(n, ast.ClassDef)
        ]
        tests = [
            (cls, n)
            for cls in classes
            for n in cls.body
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test")
        ]
        left = [walk(cls) or walk(test) for cls, test in tests]
        if any(left):
            found[module_name(path)] = all(left)
    return found


def reached(
    started: set[str], changed: list[str], deleted: list[str], files: list[Path], base: str, urls: set[str]
) -> tuple[dict[str, set[str]], set[str], set[str]]:
    """(each module the change reaches through the names it changed since ``base``, with the names it
    changes there; the modules it reaches as they load; the walks that alone ran a body it edits).

    A test depends on what it runs, pytest-testmon's model: an edited function body reaches the tests the
    record says ran it (tools/gate/ran.py), and a definition edited as its module loads (a constant, a
    class's body, a signature) reaches the bodies and the definitions that refer to it, read from the
    source (tools/gate/names.py ``name_reach``). A test module the record does not describe (one it does not
    hold, or one that ran a body changed since), or the whole selection when there is no record, takes the
    reach read from the source alone. What a name cannot carry (a deleted module, a migration, a task definition, a
    statement reached only as its module loads) reaches every module that loads it (``importing``).
    """

    if not started:
        return {}, set(), set()
    changed_tests = {module_name(p) for p in map(Path, changed) if "tests" in p.parts[:-1] and is_test(p)}
    if started <= changed_tests and all(importers(files).get(module) == set() for module in started):
        return {}, started, set()
    every = outlines(files)
    held: set[str] = set()
    found_record = ran.recorded(base, sent=os.environ.get(ran.SENT_RECORD) if os.environ.get(chain.SENT) else None)
    record = found_record.record
    tests = {module_name(path) for path in files if is_test(path)}
    exempt = urls | tests
    reverse = with_gone(importers(files), deleted, files)
    seeded = edits(changed, every, at_base(base, python(changed, every)))
    found = name_reach(seeded, every, exempt, record.started if record else None)
    names = found.names
    if record is None:
        print(f"[fast] {ran.said(found_record)}")
    else:
        # A test the record does not describe takes the reach read from the source: one it does not hold, one
        # that ran a body changed since, which may run something else now, and a source test, which reads the
        # repository's files that the record's run leaves out.
        described = record.tests - tagged(files, SOURCE) - record.changed(every)
        print(f"[fast] {ran.said(found_record, len(described & tests), len(tests))}")
        static = name_reach(seeded, every, exempt).names.keys() & (tests - described)
        names = names | {test: set() for test in record.ran(found.ran) | static}
        walking = frozenset(module for module, whole in walks(files).items() if whole)
        held = record.alone({module: edit.units for module, edit in seeded.items()}, walking)
    start = (started - seeded.keys()) | found.dynamic
    names |= {test: set() for module in found.checked for test in nearest_loader(module, tests, files)}
    return names, importing(start, reverse, files), held


def python(paths: Iterable[str], every: Container[str]) -> list[str]:
    """Those of ``paths`` that are modules of this tree."""

    return sorted(path for path in paths if path.endswith(".py") and module_name(Path(path)) in every)


def edits(paths: list[str], every: Container[str], was: dict[str, str]) -> dict[str, Edit]:
    """What changed in each module of ``paths`` since the text ``was`` holds for it (none: it is new)."""

    return {
        module_name(Path(path)): changes(was.get(path), (chain.ROOT / path).read_text(encoding="utf-8"))
        for path in python(paths, every)
    }


def requested(index: dict[tuple[tuple[str, ...], bool], set[str]], every: tuple[Route, ...]) -> dict[Route, set[str]]:
    """The files that spell a path each route answers (``/infrastructure/machines/{name}/?q=a``), each path
    resolved as Django resolves it, to the first route whose shape it fits."""

    shaped = [route for route in every if route.path is not None]
    found: dict[Route, set[str]] = {}
    for (parts, _), paths in index.items():
        if not parts:
            continue
        # A query is no part of the path: after a slash it spells a part of its own.
        asked = tuple(part for part in (*parts[:-1], parts[-1].partition("?")[0]) if part)
        route = next((route for route in shaped if fits(asked, route.path)), None)
        if route is not None:
            found.setdefault(route, set()).update(paths)
    return found


def fits(asked: tuple[str, ...], shape: tuple[str | None, ...] | None) -> bool:
    return (
        shape is not None
        and len(shape) == len(asked)
        and all(want is None or want == got for want, got in zip(shape, asked, strict=True))
    )


def seeds(paths: list[str]) -> set[str]:
    """The modules a change starts from: each Python module it touched, the
    models of the app whose migration it touched, and the module that reads
    the tasks when it touched a task's definition."""

    found = {module_name(Path(path)) for path in paths if path.endswith(".py")}
    found |= {
        ".".join(Path(path).parts[: Path(path).parts.index(MIGRATIONS)]) + ".models"
        for path in paths
        if MIGRATIONS in Path(path).parts[:-1]
    }
    return (found | {TASK_READER}) if any(defines_tasks(path) for path in paths) else found


# A migration changes its app's models as the database holds them, which no module imports.
MIGRATIONS = "migrations"
# The functions a URL module declares a route with, and the setting that names the root one.
ROUTE_CALLS = ("path", "re_path")
ROOT_URLCONF = "ROOT_URLCONF"
# The calls that start Django for a web server, which the module it imports makes as it loads.
WEB_STARTS = ("get_asgi_application", "get_wsgi_application")
# A test that reads the repository's files.
SOURCE = "source"
# A test that walks the whole estate: every page, seed, rule or kind, or every order of a workflow. Most changes
# reach one, so fast leaves it to CI's Test job unless it alone holds what changed (``selection``).
WALK = "walk"
# A test that measures what a fresh process loads as HQ starts, which it imports nothing of: a change to a module
# starting HQ loads (``starting``) selects it.
STARTUP = "startup"


class Route(NamedTuple):
    """A route a URL module declares by name: its name as a test reverses it ("namespace:name"), the URL
    module, the module its view is defined in, and its path from the root (None for a segment a converter
    fills), when a mount and a plain pattern give one."""

    name: str
    urls: str
    view: str
    definition: str | None
    path: tuple[str | None, ...] | None


@functools.cache
def routes(root: Path, files: tuple[Path, ...]) -> tuple[Route, ...]:
    """Every route the URL modules of a tree declare by name."""

    modules = {module_name(p) for p in files}
    trees = {}
    for path in files:
        text = (root / path).read_text(encoding="utf-8")
        if any(word in text for word in ("urlpatterns", ROOT_URLCONF, "Mount(", "include(")):
            trees[path] = ast.parse(text)
    mounts = mounted(trees.values(), modules)
    found = []
    for path, tree in trees.items():
        urls = module_name(path)
        bound = imported_names(tree, urls, path.name == "__init__.py")
        for name, node in declared(tree):
            pattern = node.args[0]
            shape = None
            if urls in mounts and call_name(node.func) == "path" and isinstance(pattern, ast.Constant):
                shape = segments(mounts[urls] + str(pattern.value))
            view, definition = defining_module(node.args[1], bound, modules, urls)
            found.append(Route(name, urls, view, definition, shape))
    return tuple(found)


def declared(tree: ast.Module) -> Iterator[tuple[str, ast.Call]]:
    """Each route a URL module declares by name, by its name as a caller reverses it ("namespace:name")."""

    namespace = next(
        (
            str(node.value.value)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "app_name" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        ),
        None,
    )
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and call_name(node.func) in ROUTE_CALLS and len(node.args) > 1):
            continue
        name = next(
            (k.value.value for k in node.keywords if k.arg == "name" and isinstance(k.value, ast.Constant)), None
        )
        if isinstance(name, str):
            yield (f"{namespace}:{name}" if namespace else name), node


def gone_routes(changed: list[str], deleted: list[str], every: tuple[Route, ...], base: str) -> set[str]:
    """The route names declared at ``base`` by the URL modules a change touched (one that declares a route now,
    or one it deleted) that no route of this tree declares now: a removed or renamed route, which every caller
    that still reverses it fails on."""

    urls = {route.urls for route in every}
    declares = [path for path in changed if module_name(Path(path)) in urls] + [
        path for path in deleted if path.endswith(".py")
    ]
    now = {route.name for route in every}
    return {
        name
        for text in at_base(base, declares).values()
        if any(word in text for word in ROUTE_CALLS)
        for name, _ in declared(ast.parse(text))
    } - now


def spelling(words: set[str], root: Path) -> list[str]:
    """The templates that spell one of ``words`` as a string (``{% url "name" %}``)."""

    if not words:
        return []
    either = "|".join(map(re.escape, sorted(words)))
    quoted = re.compile(rf"""["'](?:{either})["']""")
    try:
        listed = names("ls-files", "--cached", "--others", "--exclude-standard", "*.html", "*.txt", "*.xml", root=root)
    except RefError:
        return []
    return sorted(
        path
        for path in listed
        if TEMPLATES in Path(path).parts[:-1]
        and (root / path).is_file()
        and quoted.search((root / path).read_text(encoding="utf-8"))
    )


def mounted(trees: Iterable[ast.Module], modules: set[str]) -> dict[str, str]:
    """The prefix each URL module hangs off the root by: none for the one the settings name the root, and
    for another a call that pairs a prefix with its dotted name
    (``Mount("infrastructure/", "hq.domains.control_plane.urls")``, ``path("api/", include("..."))``)."""

    found = {}
    for tree in trees:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == ROOT_URLCONF for t in node.targets)
                and isinstance(node.value, ast.Constant)
                and node.value.value in modules
            ):
                found[node.value.value] = ""
            if not (isinstance(node, ast.Call) and len(node.args) > 1):
                continue
            prefix, target = node.args[:2]
            if isinstance(target, ast.Call) and call_name(target.func) == "include" and target.args:
                target = target.args[0]
            if (
                isinstance(prefix, ast.Constant)
                and isinstance(prefix.value, str)
                and isinstance(target, ast.Constant)
                and target.value in modules
            ):
                found[target.value] = prefix.value
    return found


def segments(path: str) -> tuple[str | None, ...]:
    """A route's path as the parts a spelled path splits into, None for each a converter fills."""

    return tuple(None if "<" in part else part for part in path.split("/") if part)


def call_name(func: ast.expr) -> str | None:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def imported_names(tree: ast.Module, module: str, package: bool) -> dict[str, str]:
    """Each name a module's imports bind, mapped to the dotted name it binds."""

    here = module.split(".") if package else module.split(".")[:-1]
    bound: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom):
            base = here[: len(here) - node.level + 1] if node.level else []
            source = ".".join([*base, *([node.module] if node.module else [])])
            for alias in node.names:
                bound[alias.asname or alias.name] = f"{source}.{alias.name}"
    return bound


def defining_module(view: ast.expr, bound: dict[str, str], modules: set[str], here: str) -> tuple[str, str | None]:
    """(the module of this tree a route's view expression comes from, the definition in it), as
    ``views.ListView.as_view()`` gives (``<app>.views``, ``ListView``); ``here`` when it is defined there or
    comes from outside the tree."""

    chain_: list[str] = []
    node = view
    while not isinstance(node, ast.Name):
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            chain_.insert(0, node.attr)
            node = node.value
        else:
            return here, None
    if node.id not in bound:
        return here, node.id
    dotted = [*bound[node.id].split("."), *chain_]
    for n in range(len(dotted), 0, -1):
        if ".".join(dotted[:n]) in modules:
            return ".".join(dotted[:n]), dotted[n] if n < len(dotted) else None
    return here, None


@functools.cache
def defined_naming(path: str, shown: tuple[str, ...]) -> frozenset[str | None]:
    """The top-level definitions of the module at ``path`` that name one of ``shown`` as a module names a
    file, and the classes in it that derive from one of those."""

    text = (chain.ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(text)
    definitions = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef))]
    index: dict[tuple[tuple[str, ...], bool], set[str]] = {}
    for node in definitions:
        for joined, literals in LITERALS.findall(ast.get_source_segment(text, node) or ""):
            for parts in spelled(literals):
                index.setdefault((parts, bool(joined)), set()).add(node.name)
    found = {name for path in shown for name in Naming(index).file(Path(path).parts)}
    grew = True
    while grew:
        heirs = {
            node.name
            for node in definitions
            if isinstance(node, ast.ClassDef) and any(isinstance(b, ast.Name) and b.id in found for b in node.bases)
        }
        grew = not heirs <= found
        found |= heirs
    return frozenset(found)


def reading(paths: list[str], files: list[Path]) -> set[str]:
    """The modules a change reaches through the files their source names
    (docs/Development.md, What `fast` runs, says how a path is named), so a
    test that reads a workflow, a template or a doc as text runs when it
    changes."""

    index = Naming(named(chain.ROOT, tuple(files)))
    walking = walkers(paths, files)
    paths = rendering(paths)
    # A module that names a file, and a test that imports it, one hop out: two reach much of the suite.
    near: set[str] = set()
    # A test that names a directory above a module: the modules that name a package are many.
    alone: set[str] = set()
    for parts in (Path(path).parts for path in paths):
        if parts[-1].endswith(".py"):
            near |= index(parts)
            alone |= {module for n in range(2, len(parts)) for module in index(parts[:n])}
        else:
            near |= index.file(parts)
    as_modules = {module_name(Path(path)) for path in near}
    return walking | import_reach(as_modules, importers(files), 1) | {module_name(Path(path)) for path in alone}


def walkers(paths: list[str], files: list[Path]) -> set[str]:
    """The tests tagged ``SOURCE`` that spell a glob one of ``paths`` matches, or are near a module that does:
    a check that walks the checkout names what it reads by the pattern it walks for."""

    walked = {
        module
        for pattern, modules in patterns(chain.ROOT, tuple(files)).items()
        if any(PurePosixPath(path).full_match(pattern) for path in paths)
        for module in modules
    }
    return import_reach(walked, importers(files)) & tagged(files, SOURCE)


def rendering(paths: list[str]) -> list[str]:
    """``paths``, and each template that includes or extends one of them, or loads a tag library one of them
    is, as far as that goes: a page drawn from a changed part reaches the views that render the page."""

    naming, loading = templates(chain.ROOT)
    found = list(paths)
    for path in found:
        parts = Path(path).parts
        users = naming.get(loader_name(parts), set()) if TEMPLATES in parts[:-1] else set()
        if parts[-2:-1] == ("templatetags",) and path.endswith(".py"):
            users = users | loading.get(Path(path).stem, set())
        found += sorted(users - set(found))
    return found


# The directory Django's loaders read templates from, and how a template names
# another ({% include "a/b.html" %}, {% extends %}) and loads a tag library.
TEMPLATES = "templates"
TEMPLATE_NAME = re.compile(r"""["']([^"'\s{}%]+\.(?:html|txt|xml))["']""")
LOAD = re.compile(r"{%\s*load\s+(.+?)\s*%}")


def loader_name(parts: tuple[str, ...]) -> str:
    """A template's name as a loader finds it: its path below the last templates directory above it."""

    last = len(parts) - 1 - parts[::-1].index(TEMPLATES)
    return "/".join(parts[last + 1 :])


@functools.cache
def templates(root: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(each template's name -> the templates that name it, each tag library -> the templates that load it),
    read once per tree."""

    naming: dict[str, set[str]] = {}
    loading: dict[str, set[str]] = {}
    try:
        listed = names("ls-files", "--cached", "--others", "--exclude-standard", "*.html", "*.txt", "*.xml", root=root)
    except RefError:
        # A tree outside git (a fixture's) holds no templates fast reads.
        listed = []
    for path in listed:
        if TEMPLATES not in Path(path).parts[:-1] or not (root / path).is_file():
            continue
        text = (root / path).read_text(encoding="utf-8")
        for name in TEMPLATE_NAME.findall(text):
            naming.setdefault(name, set()).add(path)
        for words in (load.split() for load in LOAD.findall(text)):
            for library in words[words.index("from") + 1 :] if "from" in words else words:
                loading.setdefault(library, set()).add(path)
    return naming, loading


class Naming:
    """The files that name a path, read from the index ``named`` builds."""

    def __init__(self, index: dict[tuple[tuple[str, ...], bool], set[str]]):
        self.index = index

    def __call__(self, parts: tuple[str, ...], *, joined: bool = False) -> set[str]:
        """The files that spell ``parts``, or only those that join it to a path before it."""

        return self.index.get((parts, True), set()) | (set() if joined else self.index.get((parts, False), set()))

    def file(self, parts: tuple[str, ...]) -> set[str]:
        """The files that name a file that is not Python: by its path or a directory above it, from the root or
        from a directory above the naming file, and by the name Django loads it by."""

        # The loader and the finders name a file from its directory, wherever it lies, from any module.
        loaded = [n for n, part in enumerate(parts[:-1]) if part in LOADED]
        found = self(parts[loaded[-1] + 1 :]) if loaded else set()
        for n in range(len(parts)):
            scope, rest = "/".join(parts[:n]), parts[n:]
            # A directory of one part is a common word and a URL's first segment ("docs/"), so it counts joined.
            above = {module for k in range(1, len(rest)) for module in self(rest[:k], joined=k == 1)}
            found |= {module for module in self(rest) | above if not scope or module.startswith(f"{scope}/")}
        return found


# The directories Django's template loaders and staticfiles finders read,
# which name a file by its path below them ("partials/table.html").
LOADED = ("templates", "static")
# A run of string literals joined by `/` (`root / "a" / "b.yml"`) or listed
# as arguments (`Path("a", "b.yml")`), and the `/` that joins it to a path
# before it, if one does.
LITERALS = re.compile(r"""(/\s*)?(["'][^"'\n]*["'](?:\s*[/,]\s*["'][^"'\n]*["'])*)""")
LITERAL = re.compile(r"""["']([^"'\n]*)["']\s*([/,]?)""")


@functools.cache
def named(root: Path, files: tuple[Path, ...]) -> dict[tuple[tuple[str, ...], bool], set[str]]:
    """(the parts of a path, whether a `/` joins it to a path before it) -> the
    files whose source spells it, read once per tree and file list."""

    index: dict[tuple[tuple[str, ...], bool], set[str]] = {}
    for path in files:
        for joined, literals in LITERALS.findall((root / path).read_text(encoding="utf-8")):
            for parts in spelled(literals):
                index.setdefault((parts, bool(joined)), set()).add(path.as_posix())
    return index


# A string that is a glob, after git's pathspec magic. A star alone names no file: a host list spells it too.
PATTERN = re.compile(r"""["'](?::\(glob\))?((?=[^"'\n]*\*)[\w.*/-]+\w|\*\*/\*)["']""")


@functools.cache
def patterns(root: Path, files: tuple[Path, ...]) -> dict[str, set[str]]:
    """Each glob a module spells, from any directory, and the modules that spell it."""

    found: dict[str, set[str]] = {}
    for path in files:
        for pattern in PATTERN.findall((root / path).read_text(encoding="utf-8")):
            found.setdefault(f"**/{pattern}", set()).add(module_name(path))
    return found


def spelled(literals: str) -> list[tuple[str, ...]]:
    """The paths a run of literals spells: the whole run, and each run of the
    arguments from the first, since `source_files(root / "a", "*.js")` names
    the directory "a"."""

    parts: list[str] = []
    found = []
    for literal, joiner in LITERAL.findall(literals):
        parts += [part for part in literal.split("/") if part]
        if joiner != "/" and parts:
            found.append(tuple(parts))
    return found


def with_gone(reverse: dict[str, set[str]], deleted: list[str], files: list[Path]) -> dict[str, set[str]]:
    """``reverse`` with the modules that still import each deleted module, which the import graph of the tree
    without it cannot resolve: those that spell ``import <module>`` or ``from <module>``, or import it from
    its package by name."""

    gone = {module_name(Path(path)) for path in deleted if path.endswith(".py")} - reverse.keys()
    if not gone:
        return reverse
    spelled = {
        module: re.compile(
            rf"^\s*(?:from\s+{re.escape(module)}\s+import\b|import\s+{re.escape(module)}\b"
            rf"|from\s+{re.escape(module.rpartition('.')[0])}\s+import\s+[^\n]*\b{re.escape(module.rpartition('.')[2])}\b)",
            re.MULTILINE,
        )
        for module in gone
    }
    texts = {module_name(path): (chain.ROOT / path).read_text(encoding="utf-8") for path in files}
    return reverse | {module: {m for m, text in texts.items() if word.search(text)} for module, word in spelled.items()}


def import_reach(start: set[str], reverse: dict[str, set[str]], hops: int | None = REACH) -> set[str]:
    """``start`` and the modules that import it, ``hops`` out, or all the way."""

    reached = frontier = set(start)
    while frontier and (hops is None or hops > 0):
        frontier = {i for m in frontier for i in reverse.get(m, ())} - reached
        reached |= frontier
        hops = None if hops is None else hops - 1
    return reached


def nearest_loader(module: str, tests: set[str], files: list[Path]) -> set[str]:
    """The test module fewest imports from ``module`` of those that load it as they load, first by name:
    any one shows the failure of a check the module makes as it loads."""

    graph = loaded(files)
    reached = frontier = {module}
    while frontier:
        if near := sorted(frontier & tests):
            return {near[0]}
        frontier = {i for m in frontier for i in graph.get(m, ())} - reached
        reached |= frontier
    return set()


def importing(start: set[str], reverse: dict[str, set[str]], files: list[Path]) -> set[str]:
    """``start`` and the modules that import it: through any import ``REACH`` out, and through the imports
    that run as a module loads (``loaded``) all the way. A deleted module is in no graph of the tree, so the
    walk all the way starts from the modules that still spell an import of it (``with_gone``)."""

    if not start:
        return set()
    graph = loaded(files)
    gone = {importer for module in start - graph.keys() for importer in reverse.get(module, ())}
    return import_reach(start, reverse) | import_reach(start | gone, graph, None)


def test_labels(files: list[Path], reached: set[str], touched: set[str]) -> tuple[list[str], int]:
    """The test modules to run: those ``chosen`` picks."""

    tests = {module_name(p): p for p in files if is_test(p)}
    return sorted(chosen(tests, reached, touched)), len(tests)


def whole_suite(files: list[Path]) -> list[str]:
    """Every test module, which a wide change runs."""

    return sorted(module_name(p) for p in files if is_test(p))


def chosen(modules: dict[str, Path], reached: set[str], touched: set[str]) -> set[str]:
    """Those of ``modules`` the change reaches, and those that name an app whose models it reaches."""

    picked = {m for m in modules if m in reached}
    # A test that names an app's models exercises them: a model label
    # ("projects.Project") or the app label given to Django.
    words = [
        re.compile(
            rf"""["']{re.escape(app)}\.[A-Z]"""
            rf"""|(?:app_label\W+|get_model\(\s*|get_app_config\(\s*)["']{re.escape(app)}["']"""
        )
        for app in touched
    ]
    for name, path in modules.items():
        if name not in picked and any(word.search((chain.ROOT / path).read_text(encoding="utf-8")) for word in words):
            picked.add(name)
    return picked


class Selected(NamedTuple):
    """The test modules to run, those of them whose walks run too, the modules whose walks are left to CI, and how
    many test modules there are."""

    labels: list[str]
    walks: list[str]
    left: list[str]
    total: int

    @property
    def every(self) -> bool:
        """Whether the change reaches every test module, the walks it leaves to CI among them."""

        return len({*self.labels, *self.left}) == self.total > 0


def selection(changed: list[str], deleted: list[str], files: list[Path], base: str) -> Selected:
    """What fast runs of the tests the change reaches: all but the walks, which CI's Test job runs. A walk runs
    when the change edits its module, a module or package it is named for (``test_seeds`` and ``seeds``), or a
    body no other test ran."""

    paths = [Path(path).with_suffix("") for path in (*changed, *deleted) if path.endswith(".py")]
    edited = {part for path in paths for part in path.parts}
    reach, touched, held = affected(changed, deleted, files, base)
    labels, total = test_labels(files, reach, touched)
    walking = walks(files)
    names = {module: module.rpartition(".")[2] for module in walking}
    run = held | {module for module, name in names.items() if {name, name.removeprefix("test_")} & edited}
    left = (walking.keys() & set(labels)) - run
    kept = {label for label in labels if label not in left or not walking[label]}
    return Selected(sorted(kept | run), sorted(run), sorted(left), total)
