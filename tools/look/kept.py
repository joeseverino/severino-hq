"""A base's shots kept between looks, so each is drawn once for every look
held against it: the baseline a visual regression tool compares with."""

import hashlib
import json
import platform
import shutil
from importlib.metadata import version
from pathlib import Path

from tools import task
from tools.look.asked import _CLOCK, _FINDINGS, _SHOTS, KEEP_BASE

# What a look found at the base, beside its shots. It is written once every page
# has been looked at, so a folder that holds it holds the whole base.
FOUND = "found.json"

# Where a run writes, the ref whose commit is named already, and the sheet laid
# over the other side alone: none decides a pixel of the base.
_DRAWS_NOTHING = frozenset({_CLOCK, _FINDINGS, _SHOTS, KEEP_BASE, "base", "css"})


def drawn_from(commit: str, lens: dict[str, bytes | None], asked: task.Usage) -> str:
    """The name of what ``commit`` draws, from everything that decides a pixel
    of it. Its clock and data are the commit's own, ``lens`` is each file laid
    over it (None for one taken out), and the rest is what was asked and what
    draws. The system's fonts and libraries are its image's, which whoever
    carries the folder between machines names (ci.yml, the Browser changes job)."""

    laid = {path: None if held is None else hashlib.sha256(held).hexdigest() for path, held in lens.items()}
    flags = {flag: said for flag, said in asked.values.items() if flag not in _DRAWS_NOTHING and said}
    draws = [version("playwright"), platform.python_version(), platform.system(), platform.machine()]
    decides = [commit, laid, flags, draws, platform.mac_ver()[0]]
    return hashlib.sha256(json.dumps(decides, sort_keys=True).encode()).hexdigest()[:32]


def folder(keep: Path, name: str) -> Path:
    """The folder of ``keep`` that holds the base ``name``, whole or empty.
    ``keep`` holds one base, so any other goes, as does one a look never finished."""

    held = keep / name
    keep.mkdir(parents=True, exist_ok=True)
    for each in keep.iterdir():
        if each != held or not (held / FOUND).is_file():
            shutil.rmtree(each)
    held.mkdir(exist_ok=True)
    return held
