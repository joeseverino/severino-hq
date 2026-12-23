"""The packages a checkout's suite lives in."""

import subprocess
from pathlib import Path


def packages(root: Path) -> tuple[str, ...]:
    """The packages a checkout's suite lives in, read from its tree so a new one joins every reader at
    once: each directory at its root that holds an ``__init__.py`` and that git does not ignore."""

    found = {entry.name for entry in root.iterdir() if (entry / "__init__.py").is_file()}
    # git check-ignore exits 1 when it ignores none of them.
    ignored = subprocess.run(["git", "check-ignore", *found], cwd=root, capture_output=True, text=True, check=False)
    return tuple(sorted(found - set(ignored.stdout.split())))
