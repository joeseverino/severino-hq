"""lint:sdk-breaking: a change that breaks what ``hq_sdk`` offers an extension
fails, unless ``PLUGIN_API_VERSION`` moves with it.

Griffe's ``find_breaking_changes`` judges it, and ``changed_types`` the annotations
griffe leaves alone. Griffe's ``check`` command would compare names alone,
since the exports are re-exported from ``hq``, and it checks the base out on a
branch two worktrees cannot both create. A break is admitted by a version past
the one main's tip speaks, which the released extensions are built against. A
branch moves the version once, to main's next, so every break a release makes
asks each extension to move once.
"""

import io
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any, override

import griffe

from tools.gate.landing import ROOT, answered, merge_base, released_fork
from tools.pipeline.plugin_identity import PLUGINS, plugin_api_version, spoken

PACKAGE = "hq_sdk"
# The SDK and the host modules it re-exports from, less the tests: griffe would parse every module
# under hq to resolve the SDK's aliases, and none of them resolves into a test.
SOURCES = (
    ":(glob)hq_sdk/**/*.py",
    ":(glob)hq/**/*.py",
    ":(glob,exclude)**/tests/**",
    ":(glob,exclude)**/test_*.py",
    ":(glob,exclude)**/tests.py",
)
# Each side is read from a copy of SOURCES; under a directory named so, griffe prints a breakage's
# file as the repository names it (its diff.py, Breakage._location).
BASE_PREFIX = "griffe-worktree-"
_COLOR = re.compile(r"\x1b\[[0-9;]*m")


class TransformedDataclasses(griffe.Extension):
    """A class made by a decorator that carries ``dataclass_transform`` (PEP 681), as
    ``hq.platform.application.display_words.display`` does, gets the ``__init__`` griffe gives a
    dataclass, so its constructor is compared too. It goes once griffe's dataclasses extension
    honors PEP 681, which it reads only ``dataclasses.dataclass`` for."""

    def on_package(self, *, pkg: griffe.Module, **kwargs: Any) -> None:
        self.walk(pkg)

    def walk(self, parent: griffe.Module | griffe.Class) -> None:
        for member in parent.members.values():
            if member.is_alias:
                continue
            if isinstance(member, griffe.Class):
                self.mark(member)
            if isinstance(member, griffe.Module | griffe.Class):
                self.walk(member)

    def mark(self, cls: griffe.Class) -> None:
        for decorator in cls.decorators:
            value = decorator.value
            if not isinstance(value, griffe.Expr) or not transforms(cls, value.canonical_path):
                continue
            arguments = value.arguments if isinstance(value, griffe.ExprCall) else []
            # The built-in dataclasses extension, which runs after this one, builds the __init__.
            decorator.value = griffe.ExprCall(griffe.ExprName("dataclass", parent="dataclasses"), arguments)


def transforms(cls: griffe.Class, path: str) -> bool:
    """Whether the function at ``path`` is decorated with ``dataclass_transform``."""

    try:
        function = cls.modules_collection[path]
    except KeyError, griffe.AliasResolutionError:
        return False
    return function.is_function and any(
        isinstance(d.value, griffe.Expr) and d.value.canonical_path.endswith(".dataclass_transform")
        for d in function.decorators
    )


def spelled(annotation: str | griffe.Expr, collection: griffe.ModulesCollection) -> str:
    """An annotation as the names an extension writes for its types: the ``hq_sdk`` export that
    reaches a type, else the object its name finally resolves to. A renamed import, a dotted module
    path, a re-export, a class moved behind its export or ``Optional[X]`` against ``X | None`` reads
    as the same type. A re-export repointed at another class reads as the same name, and griffe's
    ``find_breaking_changes`` compares the members the two classes offer under it."""

    if not isinstance(annotation, griffe.Expr):
        return annotation
    annotation = annotation.modernize()
    if isinstance(annotation, griffe.ExprName | griffe.ExprAttribute):
        path = annotation.canonical_path
        try:
            found = target(collection[path])
        except KeyError:
            return path
        return exported(collection).get(found.path, found.path) if found else path
    return "".join(spelled(part, collection) for part in annotation.iterate(flat=False))


@cache
def exported(collection: griffe.ModulesCollection) -> dict[str, str]:
    """Each object ``hq_sdk`` re-exports, by its path, to the first export that names it."""

    names: dict[str, str] = {}
    modules = [collection[PACKAGE]]
    while modules:
        module = modules.pop()
        for member in module.members.values():
            if not member.is_alias and member.is_module:
                modules.append(member)
            elif member.is_alias and member.is_public and (found := target(member)):
                names[found.path] = min(member.path, names.get(found.path, member.path))
    return names


class ParameterChangedTypeBreakage(griffe.Breakage):
    """A parameter whose annotation names another type, titled by the parameter as griffe titles
    a moved one. Griffe has no kind for it, so it borrows the attribute's words."""

    kind = griffe.BreakageKind.ATTRIBUTE_CHANGED_TYPE

    @property
    @override
    def _relative_path(self) -> str:
        return f"{super()._relative_path}({self.details})"


def changed_types(
    old: griffe.Object | griffe.Alias, new: griffe.Object | griffe.Alias, seen: set[str]
) -> Iterator[griffe.Breakage]:
    """Each public return, parameter or attribute (a property, a dataclass field) under ``old``
    whose annotation names another type in ``new``, walked as griffe's ``find_breaking_changes``
    walks members. Griffe 2.5.0 takes two differing annotations as compatible (its diff.py,
    ``_returns_are_compatible``, "TODO: Support annotation breaking changes", issue 113), so this
    goes the day griffe judges them. It over-reports a change that keeps what callers get (``str |
    None`` to ``str``, a class to ``Self``), which a version move admits; a member or parameter
    gained or dropped stays griffe's."""

    for name, member in old.all_members.items():
        if not member.is_public or name not in new.all_members:
            continue
        before, after = target(member), target(new.all_members[name])
        if before is None or after is None or before.path in seen or before.kind is not after.kind:
            continue
        seen.add(before.path)
        if before.is_module or before.is_class:
            yield from changed_types(before, after, seen)
        else:
            yield from retyped(before, after)


type Annotation = str | griffe.Expr | None


def retyped(before: griffe.Object, after: griffe.Object) -> Iterator[griffe.Breakage]:
    """Each annotation of ``before`` that names another type in ``after``."""

    pairs: list[tuple[type[griffe.Breakage], str, Annotation, Annotation]] = []
    if isinstance(before, griffe.Attribute) and isinstance(after, griffe.Attribute):
        pairs.append((griffe.AttributeChangedTypeBreakage, "", before.annotation, after.annotation))
    elif isinstance(before, griffe.Function) and isinstance(after, griffe.Function):
        pairs.append((griffe.ReturnChangedTypeBreakage, "", before.returns, after.returns))
        pairs.extend(
            (ParameterChangedTypeBreakage, parameter.name, parameter.annotation, after.parameters[name].annotation)
            for parameter in before.parameters
            if (name := parameter.name) in after.parameters
        )
    for breakage, name, was, now in pairs:
        if was is None or now is None:
            continue
        spoken = spelled(was, before.modules_collection), spelled(now, after.modules_collection)
        if spoken[0] != spoken[1]:
            yield breakage(after, *spoken, details=name)


def target(member: griffe.Object | griffe.Alias) -> griffe.Object | None:
    """What ``member`` names, or None for an alias griffe cannot follow, which its own walk skips."""

    try:
        return member.final_target if isinstance(member, griffe.Alias) else member
    except griffe.AliasResolutionError:
        return None


def load(root: Path) -> griffe.Module:
    found = griffe.load(
        PACKAGE,
        search_paths=[root],
        try_relative_path=False,
        extensions=griffe.load_extensions(TransformedDataclasses),
        resolve_aliases=True,
        resolve_external=True,
        allow_inspection=False,
    )
    if not isinstance(found, griffe.Module):
        raise TypeError(f"{PACKAGE} is no package.")
    return found


def breakages(base: str, root: Path) -> tuple[list[str], str]:
    """Each change from ``base`` to the tree at ``root`` that breaks an extension, in griffe's words,
    and the ``PLUGIN_API_VERSION`` the base speaks."""

    with tempfile.TemporaryDirectory(prefix=BASE_PREFIX) as folder:
        before, after = Path(folder, "base"), Path(folder, "head")
        archive = subprocess.run(["git", "archive", base, "--", *SOURCES], cwd=root, check=True, capture_output=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(before, filter="data")
        # The checkout as it stands: its uncommitted and untracked work, less a deleted file.
        listed = ("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *SOURCES)
        held = subprocess.run(["git", *listed], cwd=root, check=True, capture_output=True, text=True).stdout
        for name in filter(None, held.split("\0")):
            if (root / name).is_file():
                (after / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / name, after / name)
        old, new = load(before), load(after)
        found = [*griffe.find_breaking_changes(old, new), *changed_types(old, new, set())]
        lines = [_COLOR.sub("", breakage.explain(style=griffe.ExplanationStyle.ONE_LINE)) for breakage in found]
        return lines, plugin_api_version(before)


def released(root: Path) -> tuple[str, str] | None:
    """The default branch and the ``PLUGIN_API_VERSION`` its tip speaks, or None where no default
    branch exists. The tip, since a release squashes to one commit past where HEAD left it."""

    if not (released := released_fork(root)):
        return None
    ref, _ = released
    source = answered("show", f"{ref}:{PLUGINS.as_posix()}", root=root)
    return (ref, spoken(f"{ref}:{PLUGINS.as_posix()}", "\n".join(source))) if source else None


def unreleased(found: list[str], tip: str, root: Path) -> list[str]:
    """The breaks of ``found`` that also break an extension built against ``tip``: a branch that
    left it before a release still reads that release's own breaks as its change."""

    def broken(line: str) -> list[str]:
        _where, what, kind, *_ = line.split(": ")
        return [what, kind]

    against_tip = [broken(line) for line in breakages(tip, root)[0]]
    return [line for line in found if broken(line) in against_tip]


def main(argv: list[str]) -> int:
    base = merge_base(argv[0] if argv and argv[0] else None)
    print(f"lint:sdk-breaking: {PACKAGE} against {base[:9]}", flush=True)
    found, at_base = breakages(base, ROOT)
    # A pull request into main is checked out as its merge commit alone, whose first parent, the
    # base, is main's tip.
    current, (tip, on_main) = plugin_api_version(ROOT), released(ROOT) or (base, at_base)
    if int(current) > int(on_main) + 1:
        print(
            f"lint:sdk-breaking: PLUGIN_API_VERSION is {current}, and main speaks {on_main}, so this branch"
            f" already moved it: a release moves it once, to {int(on_main) + 1}. Set it to that in"
            " hq/platform/application/plugins.py and in every extension's declared api_version.",
            file=sys.stderr,
        )
        return 1
    moved = int(current) > int(on_main)
    if found and not moved and tip != base:
        found = unreleased(found, tip, ROOT)
    if not found:
        return 0
    print("\n".join(found), flush=True)
    if moved:
        print(f"lint:sdk-breaking: {len(found)} breaks above, admitted by PLUGIN_API_VERSION {on_main} -> {current}")
        return 0
    print(
        f"lint:sdk-breaking: each of the {len(found)} changes above breaks an extension built against hq_sdk."
        f" Keep the old shape, or move PLUGIN_API_VERSION to {int(on_main) + 1} in hq/platform/application/plugins.py"
        " and every extension's declared api_version with it (docs/Plugins.md).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
