"""Findings about a filesystem on a machine that is running out of space.

A full disk fails whatever writes next (a build, a backup, the database)
with an error that names the write, not the disk, so this reads the
``host.filesystem`` reading's one row per filesystem (docs/Derived-Facts.md
says how it is taken).
"""

from dataclasses import dataclass

from hq.domains.control_plane.observations.host import FILESYSTEM_KIND

from ..labels import human_bytes
from ..reading_facts import OnEachMachine, ReadingRow
from ..thresholds import Threshold
from ..tone import Tone
from ..ui import counted, ended, measured
from .model import FindingRule, LookInto
from .steps import Do, Yours

GIB = 1 << 30
MIB = 1 << 20

# A filesystem is nearly full when its free space is under both a floor and a
# share of its size. A share alone flags a large disk that still has plenty
# left; a floor alone flags every small partition (a 1 GiB /boot) for good.
ATTENTION_FREE = Threshold(2 * GIB, "bytes")
ATTENTION_SHARE = Threshold(0.10, "share")
SERIOUS_FREE = Threshold(512 * MIB, "bytes")
SERIOUS_SHARE = Threshold(0.03, "share")


@dataclass(frozen=True, slots=True)
class FilesystemSpace(ReadingRow):
    """One filesystem as its record says it."""

    KIND = FILESYSTEM_KIND

    mount: str = ""
    free_bytes: int = 0
    total_bytes: int = 0
    read_at: str = ""

    def under(self, floor: int, share: float) -> bool:
        return self.total_bytes > 0 and self.free_bytes < floor and self.free_bytes < self.total_bytes * share

    @property
    def severity(self) -> str:
        """``serious`` or ``attention`` when nearly full, else ""."""

        if self.under(SERIOUS_FREE.value, SERIOUS_SHARE.value):
            return Tone.SERIOUS
        if self.under(ATTENTION_FREE.value, ATTENTION_SHARE.value):
            return Tone.ATTENTION
        return ""


def _share(filesystem: FilesystemSpace) -> str:
    return measured(filesystem.free_bytes * 100 / filesystem.total_bytes, "%", 1)


# A filesystem whose free space, when it was read, was under both the floor
# and the share of its size: one finding per machine, at the worst
# filesystem's severity.
_nearly_full = OnEachMachine(
    rule="filesystem-nearly-full",
    row=FilesystemSpace,
    picked=lambda row: bool(row.mount and row.severity),
    severity=lambda full: Tone.SERIOUS if any(row.severity == Tone.SERIOUS for row in full) else Tone.ATTENTION,
    claim=lambda full: (
        f"The filesystem at {full[0].mount} is nearly full"
        if len(full) == 1
        else f"{counted(len(full), 'filesystem is', 'filesystems are')} nearly full"
    ),
    gist=lambda full: ended(
        "; ".join(
            f"{human_bytes(row.free_bytes)} free of {human_bytes(row.total_bytes)}"
            + (f" on {row.mount}" if len(full) > 1 else "")
            for row in full
        )
    ),
    # The mount stands in the label, so no value reads as a link's path.
    evidence=lambda row: (
        (f"Free on {row.mount}", f"{human_bytes(row.free_bytes)} of {human_bytes(row.total_bytes)} ({_share(row)})"),
    ),
    look_into=lambda row: LookInto(mount=row.mount),
)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "filesystem-nearly-full",
        "Filesystem nearly full",
        Tone.SERIOUS,
        _nearly_full,
        gathered=True,
        remedy=Yours(
            Do("Free space on the mount.", label="Free space on the mount"), "Which files to remove is yours to judge."
        ),
        bars={
            Tone.SERIOUS: f"free space is under {SERIOUS_FREE} and {SERIOUS_SHARE} of the disk",
            Tone.ATTENTION: f"free space is under {ATTENTION_FREE} and {ATTENTION_SHARE} of the disk",
        },
        clears=f"free space is back above {ATTENTION_FREE} or {ATTENTION_SHARE} of the disk",
    ),
)
