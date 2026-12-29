"""Each secret an operator handed HQ to keep for one resource, sealed to the controller."""

from typing import override

from django.db import models


class SealedSecret(models.Model):
    """A secret an operator handed HQ for one resource, sealed to the controller.

    HQ holds only the controller's public key, so the web writes this and never
    reads it back: the controller is given ``sealed`` over the bridge and opens
    it itself. Sealing binds the value to its resource and slot, so a value
    copied to another row does not open. ``sealed_secrets.set_secret`` is its
    one writer.
    """

    resource = models.ForeignKey("ManagedResource", on_delete=models.CASCADE, related_name="sealed_secrets")
    # Where the value goes on the resource, such as "calendar:address".
    slot = models.CharField(max_length=200)
    sealed = models.TextField()
    # How many times the slot has been set, so a replacement is told apart.
    version = models.PositiveIntegerField(default=1)
    set_at = models.DateTimeField()
    set_by = models.CharField(max_length=160)

    class Meta:
        constraints = (models.UniqueConstraint(fields=("resource", "slot"), name="one_sealed_secret_per_slot"),)

    @override
    def __str__(self) -> str:
        return f"A secret for {self.resource.key}"


def sealed_slots(resource_key: str) -> dict[str, str]:
    """Each slot a resource holds, sealed, for the controller to open."""

    return dict(SealedSecret.objects.filter(resource__key=resource_key).values_list("slot", "sealed"))
