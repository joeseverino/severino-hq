"""What an operator handed HQ to keep for one resource: a certificate's own
chain, and each secret, sealed to the controller."""

from typing import override

from django.db import models

from hq.platform.core.timestamped import TimestampedModel


class CertificateMaterial(TimestampedModel):
    """A certificate an operator generated elsewhere, held so it can be reused.

    The one secret HQ keeps on purpose: an internally signed certificate comes from
    an air-gapped machine, and without this reaches a proxy by copy and paste into
    a provider's web form, with another trip to the offline CA for each new place.
    """

    resource = models.OneToOneField("ManagedResource", on_delete=models.CASCADE, related_name="material")
    # The certificate and its chain, which every client of the service is sent.
    # Its private key is a SealedSecret on the same resource.
    fullchain = models.TextField()
    # Held in the clear because they are printed, not protected: an operator has
    # to see which certificate this is and when it stops working, and both are
    # readable by anyone who can already connect to the service it secures.
    fingerprint_sha256 = models.CharField(max_length=95, blank=True)
    # The names the certificate actually carries, read out of it at upload. The
    # deploy path needs them to know which proxy hosts to rebind, and the
    # service view needs them to know what this covers: neither is declared,
    # both are facts about the artifact.
    domains = models.JSONField(default=list, blank=True)
    not_after = models.DateTimeField(null=True, blank=True)
    subject = models.CharField(max_length=500, blank=True)

    @override
    def __str__(self) -> str:
        return f"The certificate for {self.resource.key}"


class SealedSecret(models.Model):
    """A secret an operator handed HQ for one resource, sealed to the controller.

    HQ holds only the controller's public key, so the web writes this and never
    reads it back: the controller is given ``sealed`` over the bridge and opens
    it itself. Sealing binds the value to its resource and slot, so a value
    copied to another row does not open. ``sealed_secrets.set_secret`` is its
    one writer.
    """

    resource = models.ForeignKey("ManagedResource", on_delete=models.CASCADE, related_name="sealed_secrets")
    # Where the value goes on the resource, such as "certificate:private_key".
    slot = models.CharField(max_length=200)
    sealed = models.TextField()
    # How many times the slot has been set, so a replacement is told apart.
    version = models.PositiveIntegerField(default=1)
    set_at = models.DateTimeField()
    set_by = models.CharField(max_length=160)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("resource", "slot"), name="one_sealed_secret_per_slot")]

    @override
    def __str__(self) -> str:
        return f"A secret for {self.resource.key}"
