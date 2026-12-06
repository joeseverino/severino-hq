"""Ansible's recap of each host a run played, as a playbook states it
(``host.recap``), in the words a run's page and its way say it."""

from collections.abc import Mapping
from typing import Any

from .run_readings import Stated, StatedKind
from .tone import Tone
from .ui import counted

RECAP = "host.recap"


def _recap(record: Mapping[str, Any]) -> Stated:
    host = str(record.get("host") or "")
    changed, failed = int(record.get("changed") or 0), int(record.get("failed") or 0)
    if failed or int(record.get("unreachable") or 0):
        return Stated(host, "Failed", Tone.SERIOUS, f"{host}: Failed")
    if changed:
        said = counted(changed, "task changes", "tasks change")
        return Stated(host, said, Tone.ATTENTION, f"{host}: {said}")
    return Stated(host, "In sync", Tone.GOOD, "")


RECAP_KIND = StatedKind("Recap", _recap)
