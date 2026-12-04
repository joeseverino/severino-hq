"""Ansible's recap of each host a run played, as a playbook states it
(``host.recap``), in the words a run's page and its way say it."""

from collections.abc import Mapping
from typing import Any

from .run_readings import StatedKind
from .tone import Tone
from .ui import counted

RECAP = "host.recap"


def _recap_said(record: Mapping[str, Any]) -> tuple[str, Tone]:
    changed, failed = int(record.get("changed") or 0), int(record.get("failed") or 0)
    if failed or int(record.get("unreachable") or 0):
        return "Failed", Tone.SERIOUS
    if changed:
        return counted(changed, "task changes", "tasks change"), Tone.ATTENTION
    return "In sync", Tone.GOOD


RECAP_KIND = StatedKind(
    "Recap",
    title=lambda record: str(record.get("host") or ""),
    describe=lambda record: _recap_said(record)[0],
    tone=lambda record: _recap_said(record)[1],
    said=lambda record: (
        "" if _recap_said(record)[1] == Tone.GOOD else f"{record.get('host')}: {_recap_said(record)[0]}"
    ),
)
