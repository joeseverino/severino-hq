"""Holding a secret for one resource, sealed so only the controller can read it.

``set_secret`` is the one writer of ``SealedSecret``. The web seals and forgets:
nothing here reads a value back, and the audit record says which slot changed
and to which version, never anything derived from the value.
"""

from django.db import transaction
from django.utils import timezone

from hq.domains.control_plane.material_models import SealedSecret
from hq.domains.control_plane.models import ManagedResource
from hq.platform.core import secrets
lazy from hq.platform.core.audit import say_on_save

from .checks import Need
from .security import Principal
lazy from .entity_links import record_name

# What HQ must hold for a command that stores a secret.
SEALS = Need("seals", lambda _subject: secrets.sealing_available(), secrets.NO_SEAL_KEY)


@transaction.atomic
def set_secret(resource: ManagedResource, slot: str, plaintext: str, principal: Principal) -> SealedSecret:
    """Seal ``plaintext`` into ``slot`` on ``resource``, replacing what it held.

    Raises ``secrets.SecretsUnavailable`` before writing anything when HQ has no
    key to seal to.
    """

    sealed = secrets.seal_for_controller(plaintext, resource_key=resource.key, slot=slot)
    row = SealedSecret.objects.select_for_update().filter(resource=resource, slot=slot).first()
    change = "set" if row is None else "replaced"
    row = row or SealedSecret(resource=resource, slot=slot, version=0)
    row.sealed = sealed
    row.version += 1
    row.set_at = timezone.now()
    row.set_by = principal.actor
    say_on_save(
        row, f"{slot} {change} on {record_name(resource.kind, resource.spec, resource.key)} (version {row.version})"
    )
    row.save()
    return row


def sealed_slots(resource_key: str) -> dict[str, str]:
    """Each slot a resource holds, sealed, for the controller to open."""

    return dict(SealedSecret.objects.filter(resource__key=resource_key).values_list("slot", "sealed"))
