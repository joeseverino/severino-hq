from pathlib import Path
from typing import override

from django.conf import settings
from django.core.management.base import CommandError
from django.utils.text import get_text_list, slugify

from hq.platform.core.management.derived import DerivedFileCommand
lazy from hq.domains.control_plane.provider_adapters import ADMITTED, CONNECTIONS, OBSERVATIONS, admitted
lazy from hq.domains.control_plane.providers import PROVIDERS, provider_reads
lazy from hq.domains.control_plane.works_with import WorksWith
lazy from hq.platform.application.connections.guides import reference_markdown, setups
lazy from hq.platform.application.labels import capfirst
lazy from hq.platform.application.switched_on import EVERY

# README is written by hand around the table, which stands between these.
BEGIN = "<!-- Written by `mise run fix` from each adapter's WORKS_WITH. -->\n"
END = "<!-- End of the written table. -->\n"


def reference_path() -> Path:
    return Path(settings.BASE_DIR) / "docs" / "Connections.md"


def readme_path() -> Path:
    return Path(settings.BASE_DIR) / "README.md"


def _unsaid(rows: dict[str, WorksWith]) -> list[str]:
    """Each connection with no row, and each kind HQ reads or changes at a
    provider that no phrase of its row holds."""

    # What each connection is used for, and under "" what needs none, which any row may say.
    reads = {provider: {read.kind for read in provider_reads().get(provider, ())} for provider in CONNECTIONS}
    for provider, connection in CONNECTIONS.items():
        reads[provider] |= {observer.name for observer in connection.composed(EVERY).observes}
    reads[""] = {kind for kind, reading in OBSERVATIONS.items() if reading.provider and reading.provider not in reads}
    changes: dict[str, set[str]] = {provider: set() for provider in reads}
    for kind, spec in PROVIDERS.items():
        # A kind with neither an action nor a sweep is a place another kind's action writes to.
        if spec.applied or (spec.connection_providers and not spec.sweeps):
            for provider in [each for each in (*spec.connection_providers, spec.issued_by) if each] or [""]:
                changes[provider].add(kind)

    def said(provider: str, column: str) -> set[str]:
        within = (rows.get(provider, WorksWith()),) if provider else rows.values()
        return {kind for row in within for kinds in getattr(row, column).values() for kind in kinds}

    return [f"a row for {provider}" for provider in CONNECTIONS if provider not in rows] + [
        f"{kind} in {column}" + (f" of {provider}" if provider else "")
        for column, expected in (("reads", reads), ("changes", changes))
        for provider, kinds in expected.items()
        for kind in sorted(kinds - said(provider, column))
    ]


def works_with_markdown() -> str:
    """README's table: each provider, what HQ reads from it and what it changes there."""

    rows: dict[str, WorksWith] = admitted(ADMITTED, "WORKS_WITH")
    observed = (each.name for kind in CONNECTIONS.values() for each in kind.composed(EVERY).observes)
    known = {*PROVIDERS, *OBSERVATIONS, *observed}
    phrases = (kinds for row in rows.values() for kinds in (*row.reads.values(), *row.changes.values()))
    if gone := sorted({kind for kinds in phrases for kind in kinds} - known):
        raise CommandError(f"A WORKS_WITH names {get_text_list(gone, 'and')}, which no adapter declares.")
    if unsaid := _unsaid(rows):
        raise CommandError(f"No WORKS_WITH says {get_text_list(unsaid, 'or')}, so README's table would leave it out.")
    lines = ["| Provider | HQ reads | HQ changes |", "| :--- | :--- | :--- |"]
    # Those a person connects, in the order to connect them, before those that need no connection.
    linked = {setup.provider: f"[{setup.label}](docs/Connections.md#{slugify(setup.label)})" for setup in setups()}
    for provider, name in (linked | {key: row.name for key, row in rows.items() if key not in linked}).items():
        row = rows[provider]
        reads = capfirst(", ".join(row.reads)) or "Nothing"
        changes = capfirst(", ".join(row.changes)) or "Nothing, only reads"
        lines.append(f"| {name} | {reads} | {changes} |")
    return "\n".join(lines) + "\n"


def _readme() -> str:
    """README as it stands, its table written afresh."""

    held = readme_path().read_text(encoding="utf-8")
    before, begin, rest = held.partition(BEGIN)
    _, end, after = rest.partition(END)
    if not (begin and end):
        raise CommandError("README.md has lost the two comments its table of providers stands between.")
    return f"{before}{begin}\n{works_with_markdown()}\n{end}{after}"


class Command(DerivedFileCommand):
    help = "Write docs/Connections.md and README's table from the providers' declarations, or --check them for drift."
    source = "the providers"

    @override
    def emitted(self) -> dict[Path, str]:
        return {reference_path(): reference_markdown(), readme_path(): _readme()}
