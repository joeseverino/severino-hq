"""The packages a checkout's suite lives in, and what the image's copy of it leaves out."""

import re
import subprocess
from pathlib import Path


def packages(root: Path) -> tuple[str, ...]:
    """The packages a checkout's suite lives in, read from its tree so a new one joins every reader at
    once: each directory at its root that holds an ``__init__.py`` and that git does not ignore."""

    found = {entry.name for entry in root.iterdir() if (entry / "__init__.py").is_file()}
    # git check-ignore exits 1 when it ignores none of them.
    ignored = subprocess.run(["git", "check-ignore", *found], cwd=root, capture_output=True, text=True, check=False)
    return tuple(sorted(found - set(ignored.stdout.split())))


# The image's copy of the checkout into /app, with what it leaves out.
IMAGE_COPY = re.compile(r"^COPY ((?:--exclude=\S+ )+)\. /app$", re.MULTILINE)


def image_excludes(root: Path) -> tuple[str, ...]:
    """What the image's copy of the checkout leaves out of /app: another stage's input only."""

    dockerfile = root / "Dockerfile"
    copy = IMAGE_COPY.search(dockerfile.read_text(encoding="utf-8")) if dockerfile.is_file() else None
    return tuple(re.findall(r"--exclude=(\S+)", copy[1])) if copy else ()
