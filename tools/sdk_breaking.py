"""lint:sdk-breaking: a change that breaks what ``hq_sdk`` offers an extension
fails, unless ``PLUGIN_API_VERSION`` moves with it.

Griffe's ``find_breaking_changes`` judges it, and ``changed_returns`` the return
types griffe leaves alone. Griffe's ``check`` command would compare names alone,
since the exports are re-exported from ``hq``, and it checks the base out on a
branch two worktrees cannot both create. A break is admitted by a version other
than the base's or the released extensions'. A branch moves the version once, to
main's next, so every break a release makes asks each extension to move once.
"""

import io
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import griffe

from tools.gate.chain import ROOT, answered, merge_base, released_fork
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
            if member.is_class:
                self.mark(member)
            if member.is_module or member.is_class:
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


def spelled(annotation: str | griffe.Expr) -> str:
    """An annotation as the names it resolves to, so a renamed import or ``Optional[X]`` against
    ``X | None`` reads as the same type."""

    if not isinstance(annotation, griffe.Expr):
        return annotation
    return "".join(
        part if isinstance(part, str) else part.canonical_path for part in annotation.modernize().iterate(flat=True)
    )


def changed_returns(
    old: griffe.Object | griffe.Alias, new: griffe.Object | griffe.Alias, seen: set[str]
) -> Iterator[griffe.Breakage]:
    """Each public function under ``old`` whose return annotation names another type in ``new``,
    walked as griffe's ``find_breaking_changes`` walks members. Griffe 2.4.1 takes two differing
    annotations as compatible (its diff.py, ``_returns_are_compatible``, "TODO: Support annotation
    breaking changes", issue 113), so this goes the day griffe judges them. It over-reports a
    change that keeps what callers get (``str | None`` to ``str``, a class to ``Self``, a class
    moved between modules), which a version move admits; a return gained or dropped stays griffe's."""

    for name, member in old.all_members.items():
        if not member.is_public or name not in new.all_members:
            continue
        before, after = target(member), target(new.all_members[name])
        if before is None or after is None or before.path in seen or before.kind is not after.kind:
            continue
        seen.add(before.path)
        if isinstance(before, griffe.Function) and isinstance(after, griffe.Function):
            was, now = before.returns, after.returns
            if was is not None and now is not None and spelled(was) != spelled(now):
                yield griffe.ReturnChangedTypeBreakage(after, was, now)
        elif before.is_module or before.is_class:
            yield from changed_returns(before, after, seen)


def target(member: griffe.Object | griffe.Alias) -> griffe.Object | None:
    """What ``member`` names, or None for an alias griffe cannot follow, which its own walk skips."""

    try:
        return member.final_target if isinstance(member, griffe.Alias) else member
    except griffe.AliasResolutionError:
        return None


def load(root: Path) -> griffe.Module:
    return griffe.load(
        PACKAGE,
        search_paths=[root],
        try_relative_path=False,
        extensions=griffe.load_extensions(TransformedDataclasses),
        resolve_aliases=True,
        resolve_external=True,
        allow_inspection=False,
    )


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
        found = [*griffe.find_breaking_changes(old, new), *changed_returns(old, new, set())]
        lines = [_COLOR.sub("", breakage.explain(style=griffe.ExplanationStyle.ONE_LINE)) for breakage in found]
        return lines, plugin_api_version(before)


def released(root: Path) -> str | None:
    """The ``PLUGIN_API_VERSION`` released extensions speak: the default branch's where HEAD left
    it, or None where no default branch exists."""

    if not (released := released_fork(root)):
        return None
    ref, fork = released
    source = answered("show", f"{fork}:{PLUGINS.as_posix()}", root=root)
    return spoken(f"{ref}:{PLUGINS.as_posix()}", "\n".join(source)) if source else None


def main(argv: list[str]) -> int:
    base = merge_base(argv[0] if argv and argv[0] else None)
    print(f"lint:sdk-breaking: {PACKAGE} against {base[:9]}", flush=True)
    found, at_base = breakages(base, ROOT)
    current, on_main = plugin_api_version(ROOT), released(ROOT)
    if on_main is not None and int(current) not in {int(on_main), int(on_main) + 1}:
        print(
            f"lint:sdk-breaking: PLUGIN_API_VERSION is {current}, and main speaks {on_main}, so this branch"
            f" already moved it: a release moves it once, to {int(on_main) + 1}. Set it to that in"
            " hq/platform/application/plugins.py and in every extension's declared api_version.",
            file=sys.stderr,
        )
        return 1
    if not found:
        return 0
    print("\n".join(found), flush=True)
    moved = [version for version in (at_base, on_main) if version is not None and version != current]
    if moved:
        print(f"lint:sdk-breaking: {len(found)} breaks above, admitted by PLUGIN_API_VERSION {moved[0]} -> {current}")
        return 0
    print(
        f"lint:sdk-breaking: each of the {len(found)} changes above breaks an extension built against hq_sdk."
        " Keep the old shape, or move PLUGIN_API_VERSION in hq/platform/application/plugins.py"
        " and every extension's declared api_version with it (docs/Plugins.md).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
