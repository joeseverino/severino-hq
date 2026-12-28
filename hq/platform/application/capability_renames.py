"""The migration operation that moves stored rows to a capability's new name.

A rule left under an old name matches nothing, so a deny would quietly loosen;
a pending approval is moved and its fingerprint recomputed; a settled one keeps
its name as history.
"""

from collections.abc import Callable, Mapping
from typing import Any

from django.db import migrations

# Loaded once a migration runs, when the apps are.
lazy from .approval_subjects import fingerprint

# The host migration whose state the operation reads. A migration using the
# operation depends on it. It moves only to a migration that replaces it:
# Django refuses a history where an applied migration's dependency is not applied.
CAPABILITY_ROWS = ("control_plane", "0001_squashed_0140_a_firewalls_path_is_saved")


def _moving(renamed: Mapping[str, str]) -> Callable[[Any, Any], None]:
    def move(apps: Any, _schema_editor: Any) -> None:
        rules = apps.get_model("control_plane", "CapabilityRule").objects
        held = apps.get_model("control_plane", "ApprovalRequest").objects
        for old, new in renamed.items():
            rules.filter(capability=old).update(capability=new)
            for pending in held.filter(capability=old, state="pending"):
                pending.capability = new
                pending.content_fingerprint = fingerprint(new, pending.target, pending.payload, pending.baseline)
                pending.save(update_fields=["capability", "content_fingerprint"])

    return move


class RenameCapabilities(migrations.RunPython):
    """Move each standing rule and pending approval from an old capability name (a key) to its new one."""

    def __init__(self, renamed: Mapping[str, str]) -> None:
        self.renamed = dict(renamed)
        super().__init__(_moving(self.renamed), _moving({new: old for old, new in self.renamed.items()}))
