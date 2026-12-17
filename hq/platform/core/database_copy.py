"""A copy of a database file, opened as the default database, for a command
that must run on real data without writing to it."""

import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.utils import load_backend


def copy(path: Path, to: Path) -> None:
    """``path`` copied to ``to``, read through a read-only connection, so a
    server writing to it meanwhile is never held back. With no write-ahead
    log beside it no server has it open, and it is read as unchanging, which
    asks for no shared-memory file to be made beside it either: a read-only
    sandbox can copy it."""

    unchanging = "" if path.with_name(f"{path.name}-wal").exists() else "&immutable=1"
    source = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro{unchanging}", uri=True)
    target = sqlite3.connect(to)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


@contextmanager
def connected(path: Path) -> Iterator[None]:
    """The default database is the file at ``path`` while the block runs.

    A migration's ``RunPython`` writes through the default database, as at boot,
    so the copy has to be that database, not a second alias beside it."""

    settings = {**connections[DEFAULT_DB_ALIAS].settings_dict, "NAME": str(path)}
    replacement = load_backend(settings["ENGINE"]).DatabaseWrapper(settings, DEFAULT_DB_ALIAS)
    original = connections[DEFAULT_DB_ALIAS]
    connections[DEFAULT_DB_ALIAS] = replacement
    try:
        yield
    finally:
        replacement.close()
        connections[DEFAULT_DB_ALIAS] = original


@contextmanager
def on_a_copy(path: Path) -> Iterator[Path]:
    """The default database is a copy of ``path`` in a temporary directory,
    removed when the block ends."""

    if not path.is_file():
        raise CommandError(f"{path} is not a database file.")
    with tempfile.TemporaryDirectory() as folder:
        copied = Path(folder) / path.name
        copy(path, copied)
        with connected(copied):
            yield copied
