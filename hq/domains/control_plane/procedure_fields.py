"""The migration operation that drops retired fields from every stored adopted
procedure.

``AdoptedProcedure`` forbids a field it does not declare, so a catalog that
still holds one cannot be read. The catalog's digest is left as adopted: it
names the adoption, and the next adoption writes a new one.
"""

from collections.abc import Callable
from typing import Any

from django.db import migrations


def _dropping(retired: frozenset[str]) -> Callable[[Any, Any], None]:
    def drop(apps: Any, _schema_editor: Any) -> None:
        for catalog in apps.get_model("control_plane", "AdoptedCatalog").objects.all():
            procedures = [
                {key: value for key, value in procedure.items() if key not in retired}
                for procedure in catalog.procedures
            ]
            if procedures != catalog.procedures:
                catalog.procedures = procedures
                catalog.save(update_fields=["procedures"])

    return drop


class RetireProcedureFields(migrations.RunPython):
    """Drop each named field from every adopted procedure."""

    def __init__(self, *retired: str) -> None:
        self.retired = frozenset(retired)
        super().__init__(_dropping(self.retired), migrations.RunPython.noop)
