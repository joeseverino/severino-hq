"""The rules a template, stylesheet or module keeps on its own, each judged one file at a time.

One declaration for both doors: the host's quick gate (``lint:file-rules``)
hands it the files a change touched, and the extension check
(``plugin_validation``) reads a package's whole tree. Each rule carries the
cases it refuses and passes, which one test walks.

A host template is named as Django loads it (``partials/_empty_state.html``),
and any other file by its path from the root (``static/css/app/page.css``).
"""

import argparse
import functools
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

lazy import django
lazy from django.apps import apps

Finds = Callable[[str], Iterable[tuple[int, str]]]

# What no rule reads: a vendored copy, a build, an installed tree.
IGNORED = ("**/vendor/**", "**/node_modules/**", "**/*.min.js")
# This module spells each refused form in its cases.
HERE = "hq/platform/application/file_rules.py"


@dataclass(frozen=True)
class Rule:
    """A rule over one file: what it finds in a file's text, the files it
    reads and skips (globs over a file's name), and its cases."""

    fix: str
    reads: tuple[str, ...]
    finds: Finds
    refuses: tuple[str, ...]
    passes: tuple[str, ...] = ()
    skips: tuple[str, ...] = ()

    def holds(self, name: str) -> bool:
        path = PurePosixPath(name)
        return any(map(path.full_match, self.reads)) and not any(map(path.full_match, (*self.skips, *IGNORED)))


def _line(text: str, at: int) -> int:
    return text.count("\n", 0, at) + 1


def matching(pattern: str) -> Finds:
    """A rule's finder: each match of ``pattern``."""

    compiled = re.compile(pattern)

    def finds(text: str) -> list[tuple[int, str]]:
        return [(_line(text, found.start()), " ".join(found.group().split())) for found in compiled.finditer(text)]

    return finds


def _django() -> None:
    """Django's apps, for a rule whose words come from a model's module; configured from DJANGO_SETTINGS_MODULE."""

    if not apps.ready:
        django.setup()


# A table's tracks after its row's tick-box: the one that names the rows, then the rest.
_TABLE_TRACKS = re.compile(r"grid-template-columns:\s*var\(--lead,\)\s*\[name\]\s*auto\s+repeat\((\d+),")


def _table_tracks(text: str) -> Iterator[tuple[int, str]]:
    from hq.platform.application.table_layout import TRACKS

    found = list(_TABLE_TRACKS.finditer(text))
    if [track[1] for track in found] != [str(TRACKS - 1)]:
        yield _line(text, found[0].start()) if found else 1, f"{len(found)} grids for {TRACKS} tracks"


@functools.cache
def _procedure_names() -> re.Pattern[str]:
    _django()
    from hq.platform.core.example_estate.automation import PROCEDURES, REVISION

    named = {REVISION}
    for procedure in PROCEDURES:
        named |= {procedure["declaration"]["id"], procedure["playbook"], procedure["sidecar"]}
    return re.compile("|".join(map(re.escape, sorted(named))))


def _procedures_named(text: str) -> Iterator[tuple[int, str]]:
    for found in _procedure_names().finditer(text):
        yield _line(text, found.start()), found.group()


_HOST_MODULES = ("hq/**/*.py",)
_HOST_LEFT_OUT = ("hq/**/tests/**", "hq/**/migrations/**", HERE)

RULES: dict[str, Rule] = {
    "extension-template": Rule(
        "A page returns its body as parts (hq_sdk.pages): an extension ships no templates directory",
        ("**/templates/**",),
        matching(r"\A"),
        refuses=("",),
    ),
    "outside-link": Rule(
        "Write {% entity url|outside label=name %} or {% outside_link %}, which open a page outside HQ",
        ("**/*.html",),
        matching(r'<a\b[^>]*(?:href="https?:|rel="noopener|target="_blank"|class="external-link)'),
        refuses=('<a href="https://example.com/">Example</a>', '<a href="{{ url }}" target="_blank">Run</a>'),
        passes=('<a href="{% url "projects:list" %}">Projects</a>',),
        skips=("partials/_outside_link.html",),
    ),
    "table-tracks": Rule(
        "A row's grid is its table's and DataTable refuses more columns than TRACKS: the grid holds that many",
        ("static/css/**/tables.css",),
        _table_tracks,
        refuses=(".data-table { grid-template-columns: var(--lead,) [name] auto repeat(3, auto); }",),
        passes=(".data-table { grid-template-columns: var(--lead,) [name] auto repeat(15, auto); }",),
    ),
    "offer-route": Rule(
        "Reach a declaration's edit or removal, or a held request's decision, through the command its view runs"
        " (command_routes.command_reach), never by the route's name",
        (*_HOST_MODULES, "**/*.html"),
        matching(r"""["']control_plane:(?:edit|remove|approval_approve|approval_reject)["']"""),
        refuses=(
            'reverse("control_plane:edit", kwargs={"key": key})',
            "{% url 'control_plane:remove' key %}",
            '<a href="{% url "control_plane:approval_approve" approval_id=id %}">',
            "<a href=\"{% url 'control_plane:approval_reject' approval_id=id %}\">",
        ),
        passes=('reverse("control_plane:detail", kwargs={"key": key})',),
        # A benchmark visits each page, and the example estate records the door its rows came through.
        skips=(
            *_HOST_LEFT_OUT,
            "hq/platform/core/bench_requests.py",
            "hq/platform/core/example_estate/history.py",
        ),
    ),
    "seeded-procedure": Rule(
        "The host draws a playbook from the adopted catalog alone: name none of the example homelab's",
        (*_HOST_MODULES, "**/*.html"),
        _procedures_named,
        refuses=('OPERATION = "homelab.cache_flush"',),
        passes=("OPERATION = manifest.id",),
        skips=(*_HOST_LEFT_OUT, "hq/platform/core/example_estate/**"),
    ),
}


def _name(relative: PurePosixPath) -> str:
    """A file's name for the rules: a host template's is the one Django loads it by."""

    return relative.as_posix().removeprefix("templates/")


def _files(named: Path) -> Iterator[Path]:
    """``named``, or each file under it outside hidden directories (a virtualenv, git's own)."""

    if not named.is_dir():
        yield named
        return
    for top, directories, files in named.walk():
        directories[:] = [name for name in directories if not name.startswith(".")]
        yield from (top / name for name in files)


def violations(source_root: str | Path, *within: str | Path) -> dict[str, list[str]]:
    """Each rule's ``path:line: found`` lines, by rule, over the files ``within``
    names under ``source_root`` (a directory: each file under it), by default all."""

    root = Path(source_root).resolve()
    paths = sorted({path for named in map(Path, within or (root,)) for path in _files(named.resolve())})
    found: dict[str, list[str]] = {}
    for path in paths:
        relative = PurePosixPath(path.relative_to(root).as_posix())
        held = [(key, rule) for key, rule in RULES.items() if rule.holds(_name(relative))]
        try:
            text = path.read_text(encoding="utf-8") if held else ""
        except UnicodeDecodeError:  # noqa: S112 - an image or font is no source
            continue
        for key, rule in held:
            found.setdefault(key, []).extend(f"{relative}:{line}: {what}" for line, what in rule.finds(text))
    return {key: lines for key, lines in found.items() if lines}


def report(source_root: str | Path, *within: str | Path) -> bool:
    """Print each rule's violations under its fix; whether there were any."""

    found = violations(source_root, *within)
    for key, lines in found.items():
        print(f"{RULES[key].fix} ({key}):", *(f"- {line}" for line in lines), sep="\n")
    return bool(found)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("source_root", type=Path)
    parser.add_argument("files", nargs="*", type=Path, help="Only these, as the quick gate hands it a change's files")
    args = parser.parse_args()
    return int(report(args.source_root, *args.files))


if __name__ == "__main__":
    sys.exit(main())
