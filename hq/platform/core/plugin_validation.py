"""For an extension's source tree: the static checks it must pass, each read without importing the extension.

Its Python imports are Ruff's to hold (tools/pipeline/extension-imports.toml),
the rules a file keeps on its own ``file_rules``, and the rest the ast-grep
rules ``plugin:check`` names.
"""

import argparse
import ast
from pathlib import Path

lazy from hq.platform.application import file_rules

# Sentence checks ------------------------------------------------------------

# A value HQ did not write (a registrar's name, a provider's phrase, a label
# someone typed) can carry its own period: "Example, Inc." closed with
# ``f"... {registrar}."`` reads "Example, Inc..". ``ui.ended`` adds the full
# stop only when the text has none, so no f-string that builds page text closes
# ``{value}.`` by hand. A value is left bare only where the source shows it is
# the host's own words: a ``!r`` or a format spec, an UPPER_CASE constant, one
# of the host's phrase functions, or a choice between two literals. The
# argument of a ``raise`` is left out: it reaches a log, not a page.

# HQ's own phrase functions: their words end on a literal HQ wrote.
_OWN_PHRASES = frozenset(
    {"counted", "Span", "span", "the_last", "when", "when_day", "when_exact", "expiry_phrase", "human_bytes"}
)
# Builders whose template is markup, where ``ended`` cannot reach the text.
_MARKUP = frozenset({"format_html"})
# The helper itself, which is where the full stop is written.
_CLOSERS = frozenset({"ended"})
# String methods whose argument is a name's prefix or suffix ("noun."), never a sentence.
_AFFIXES = frozenset({"removeprefix", "removesuffix", "startswith", "endswith"})


def _node_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _constant(node: ast.AST) -> bool:
    name = _node_name(node)
    return bool(name) and name.isupper()


def _hq_words(value: ast.AST) -> bool:
    """Whether the source shows the value is HQ's own words."""

    if isinstance(value, ast.FormattedValue):
        if value.conversion == ord("r") or value.format_spec is not None:
            return True
        value = value.value
    if isinstance(value, ast.Constant) or _constant(value):
        return True
    if isinstance(value, ast.Call):
        return _node_name(value.func) in _OWN_PHRASES or (
            isinstance(value.func, ast.Attribute) and _constant(value.func.value)
        )
    if isinstance(value, ast.IfExp):
        return all(isinstance(branch, ast.Constant) for branch in (value.body, value.orelse))
    return False


def _ends_on(node: ast.AST) -> list[ast.AST]:
    """The values text ends on: none when it ends on a literal HQ wrote."""

    if isinstance(node, ast.Constant):
        return []
    if isinstance(node, ast.JoinedStr):
        return _ends_on(node.values[-1]) if node.values else []
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _ends_on(node.right)
    if isinstance(node, ast.IfExp):
        return _ends_on(node.body) + _ends_on(node.orelse)
    return [node]


def _openings(node: ast.AST) -> set[str]:
    """The characters text can open with; "" where the source cannot say."""

    if isinstance(node, ast.Constant):
        return {str(node.value)[:1]}
    if isinstance(node, ast.JoinedStr):
        return _openings(node.values[0]) if node.values else {""}
    if isinstance(node, ast.FormattedValue):
        return _openings(node.value)
    if isinstance(node, ast.IfExp):
        return _openings(node.body) | _openings(node.orelse)
    return {""}


def _closes_sentence(text: str, after: ast.AST | None) -> bool:
    """Whether literal text right after a value ends a sentence there.

    "." at the end, or before a space or a value that opens with one; ".json"
    or the dot between two values of a hostname is no sentence end.
    """

    if not text.startswith("."):
        return False
    rest = text[1:]
    if rest:
        return rest[0].isspace() or (after is None and not rest.strip())
    return after is None or any(opening.isspace() for opening in _openings(after) if opening)


def _opens_on_a_close(node: ast.AST) -> bool:
    """Whether text opens by ending the sentence before it: ". Next", "."; ".part" does not."""

    if isinstance(node, ast.Constant):
        return _closes_sentence(str(node.value), None)
    if isinstance(node, ast.JoinedStr) and node.values:
        first, *rest = node.values
        if isinstance(first, ast.Constant):
            return _closes_sentence(str(first.value), rest[0] if rest else None)
        return isinstance(first, ast.FormattedValue) and _opens_on_a_close(first.value)
    if isinstance(node, ast.IfExp):
        return _opens_on_a_close(node.body) or _opens_on_a_close(node.orelse)
    return False


def _bare_closes(node: ast.AST) -> list[ast.AST]:
    """Each value a sentence closes on with a period written by hand."""

    if isinstance(node, ast.JoinedStr):
        parts = node.values
        afters: list[ast.expr | None] = [*parts[2:], None]
        return [
            value
            for value, following, after in zip(parts, parts[1:], afters, strict=False)
            if isinstance(value, ast.FormattedValue)
            and isinstance(following, ast.Constant)
            and _closes_sentence(str(following.value), after)
        ]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and _opens_on_a_close(node.right):
        return _ends_on(node.left)
    return []


def _template_close(node: ast.AST) -> bool:
    """A ``str.format`` template that closes a sentence on a field: "Saved: {target}."."""

    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.rstrip().endswith("}.")


def _left_out(tree: ast.AST) -> set[int]:
    """The nodes under a ``raise``, in a markup builder's or affix test's call, or in ``ended`` itself."""

    skipped: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Raise)
            or (isinstance(node, ast.Call) and _node_name(node.func) in _MARKUP | _AFFIXES)
            or (isinstance(node, ast.FunctionDef) and node.name in _CLOSERS)
        ):
            skipped.update(id(inner) for inner in ast.walk(node))
    return skipped


def _shown(value: ast.AST) -> str:
    return ast.unparse(value.value if isinstance(value, ast.FormattedValue) else value)


def _closes_by_hand(tree: ast.AST) -> list[tuple[int, str]]:
    """``(line, value)`` for each page sentence that closes on a value with a hand-written period."""

    skipped = _left_out(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in skipped or not isinstance(node, ast.expr):
            continue
        found.extend((node.lineno, _shown(value)) for value in _bare_closes(node) if not _hq_words(value))
        if isinstance(node, ast.Constant) and _template_close(node):
            found.append((node.lineno, str(node.value)))
    return found


# Where page text is not built: a test, a migration, a management command's output.
_SENTENCE_LEFT_OUT = frozenset({"tests", "migrations", "management"})


def sentence_closes(source_root: str | Path, *within: str | Path) -> list[str]:
    """Return stable ``path:line: value`` lines for each page sentence closed on a value by hand, in the
    modules ``within`` names under ``source_root`` (a directory: each module under it), by default all."""

    root = Path(source_root).resolve()
    modules = {
        module
        for named in map(Path, within or (root,))
        for module in (named.resolve().rglob("*.py") if named.is_dir() else (named.resolve(),))
    }
    found: list[str] = []
    for path in sorted(modules):
        relative = path.relative_to(root)
        if _SENTENCE_LEFT_OUT & set(relative.parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except OSError, SyntaxError:  # noqa: S112 - Ruff reports a file that does not parse
            continue
        found.extend(f"{relative}:{line}: {value}" for line, value in sorted(_closes_by_hand(tree)))
    return found


def _report(heading: str, violations: list[str]) -> bool:
    """Print one check's violations under its heading; whether there were any."""

    if violations:
        print(heading)
        for violation in violations:
            print(f"- {violation}")
    return bool(violations)


_SENTENCES = (
    'Page sentences closed on a value with a hand-written period; write ended(f"... {value}")'
    " from hq_sdk.ui, which keeps a value's own period:"
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=("Reject page sentences closed on a value by hand and files that break a rule of file_rules.")
    )
    parser.add_argument("source_root", type=Path)
    parser.add_argument(
        "modules",
        nargs="*",
        type=Path,
        help="Only these modules' page sentences (a directory: each module under it), as the host's quick gate"
        " hands them",
    )
    args = parser.parse_args()
    if args.modules:
        return int(_report(_SENTENCES, sentence_closes(args.source_root, *args.modules)))
    if not any(args.source_root.rglob("*.py")):
        # A root that holds no package would pass every check by checking nothing.
        print(f"{args.source_root} holds no Python package to check.")
        return 2
    refused = [
        _report(_SENTENCES, sentence_closes(args.source_root)),
        file_rules.report(args.source_root),
    ]
    if any(refused):
        return 1
    print("HQ SDK sentence and file rules passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
