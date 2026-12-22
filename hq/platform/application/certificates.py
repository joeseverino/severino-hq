"""Taking a certificate an operator generated elsewhere, and holding it safely.

`cert-gen <service>.home.arpa` signs on the Mac against an air-gapped CA behind
a passphrase, so HQ cannot issue an internal certificate and does not pretend
to. It does what comes after: installs it where it belongs, keeps it for the
next install, and says when it is about to stop working. Only the leaf and its
key move, the pair otherwise pasted into a provider's form by hand.
"""

import mimetypes
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from django.db import transaction
from django.utils import timezone
from pydantic import Field

from hq.domains.control_plane.desired_state import desired_fingerprint
from hq.domains.control_plane.models import CertificateMaterial, ManagedResource
from hq.domains.control_plane.provider_adapters.tls import (
    CERTIFICATE_KIND,
    UPLOADED_CERTIFICATE_KIND,
    TLSCertificateStatus,
)
from hq.domains.control_plane.providers import reported
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.core import secrets
from hq.platform.core.audit import say_on_save
from hq.platform.core.secrets import NO_SEAL_KEY

from .answer_fields import CallMessage
from .command_fields import Describe
from .derivations import written_with
from .infrastructure import delivery_targets
from .moments import moment, when_day
from .projection import iso, projected
from .record_errors import CertificateError, PolicyError
from .records.saves import held
from .sealed_secrets import sealed_slots, set_secret
from .security import Principal
from .ui import ended
lazy from .asks import APPLIES_SHORTLY

UPLOAD = "certificate.upload"


def served(resource: Any) -> TLSCertificateStatus | None:
    """What every place served of a certificate HQ issues when last read, or
    None before that and for a record of any other kind."""

    return reported(resource, TLSCertificateStatus) if resource.kind == CERTIFICATE_KIND and resource.status else None


def certificate_expires(resource: Any) -> datetime | None:
    """When the certificate ``resource`` declares expires: as served for one HQ
    issues, as read from the file for one uploaded. None while unknown."""

    if resource.kind == UPLOADED_CERTIFICATE_KIND:
        return _uploaded_expiries().get(resource.pk)
    found = served(resource)
    return moment(found.not_after) if found else None


@projected
def _uploaded_expiries() -> dict[Any, datetime | None]:
    # An upload writes its record's row too (``store_certificate``).
    with written_with(CertificateMaterial._meta.db_table, frozenset({ManagedResource._meta.db_table})):
        return dict(CertificateMaterial.objects.values_list("resource_id", "not_after"))


# Where an uploaded certificate's private key is sealed; the controller's
# uploadedReconcile reads it from the same slot.
PRIVATE_KEY_SLOT = "certificate:private_key"
PEM = "application/x-pem-file"
# A file handed over by its name is typed by it, and the platform's table
# knows no PEM file.
mimetypes.add_type(PEM, ".pem")


@dataclass(frozen=True, slots=True)
class UploadCertificateCommand:
    fullchain: Annotated[
        str,
        Field(title="Certificate chain", json_schema_extra={"contentMediaType": PEM}),
        Describe("The certificate and its chain, PEM-encoded."),
    ]
    # Written, never read back: no answer or form draws it again.
    private_key: Annotated[
        str,
        Field(json_schema_extra={"contentMediaType": PEM, "writeOnly": True}),
        Describe("The certificate's private key, PEM-encoded."),
    ]


def inspect(fullchain: str, private_key: str) -> dict[str, Any]:
    """Read the certificate, and prove the key belongs to it.

    The pairing check is the point. A mismatched pair is accepted by every
    editor and every clipboard and fails only when a browser refuses the
    handshake: after deployment, on a service that was working before.
    """

    try:
        certificate = x509.load_pem_x509_certificate(fullchain.encode())
    except (ValueError, TypeError) as exc:
        raise CertificateError("Not a PEM certificate. Paste the contents of fullchain.pem.") from exc
    try:
        key = serialization.load_pem_private_key(private_key.encode(), password=None)
    except TypeError as exc:
        raise CertificateError("The private key has a passphrase. Export it without one.") from exc
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise CertificateError("Not a PEM private key. Paste the contents of the .key file.") from exc

    if key.public_key().public_numbers() != certificate.public_key().public_numbers():
        raise CertificateError("The private key does not match the certificate.")

    expires = certificate.not_valid_after_utc
    if expires <= timezone.now():
        raise CertificateError(f"The certificate expired on {when_day(expires)}. Upload a current one.")
    return {
        "fingerprint_sha256": certificate.fingerprint(hashes.SHA256()).hex(),
        "not_after": expires,
        "subject": certificate.subject.rfc4514_string()[:500],
        "domains": _names(certificate),
    }


def _names(certificate: x509.Certificate) -> list[str]:
    try:
        extension = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return []
    except ValueError as exc:
        # Extensions parse on first read, which refuses one RFC 5280 forbids.
        raise CertificateError("The certificate's extensions are malformed. Issue it again.") from exc
    return [name.lower() for name in extension.value.get_values_for_type(x509.DNSName)]


class CertificateStored(TypedDict):
    """The certificate HQ now holds for a record, told without the material itself."""

    ok: Literal[True]
    resource: Annotated[str, Describe("The key of the certificate record that holds the pair.")]
    fingerprint_sha256: Annotated[str, Describe("The uploaded certificate's SHA-256 fingerprint.")]
    not_after: Annotated[str, Describe("When the uploaded certificate expires, an ISO 8601 date-time.")]
    domains: Annotated[list[str], Describe("The names the uploaded certificate covers.")]
    message: CallMessage


@transaction.atomic
def store_certificate(
    command: UploadCertificateCommand,
    *,
    principal: Principal,
    current: ManagedResource,
) -> CertificateStored:
    """Hold an uploaded pair against an existing certificate declaration.

    The ``certificate.upload`` capability, which authorizes it. The key is
    sealed to the controller, and the upload is refused before touching
    anything when HQ has no key to seal to: a store that quietly degrades to
    plaintext is worse than none, because the operator would believe otherwise.
    """

    resource = held(current, None)
    details = inspect(command.fullchain, command.private_key)
    try:
        set_secret(resource, PRIVATE_KEY_SLOT, command.private_key, principal)
    except secrets.SecretsUnavailable as exc:
        # Sealing fails only for want of the controller's key.
        raise PolicyError(NO_SEAL_KEY) from exc

    CertificateMaterial.objects.update_or_create(
        resource=resource,
        defaults={
            "fullchain": command.fullchain,
            "fingerprint_sha256": details["fingerprint_sha256"],
            "not_after": details["not_after"],
            "subject": details["subject"],
            "domains": details["domains"],
        },
    )
    # What it covers, written where a failed resolution cannot lose it: a
    # certificate whose install target is removed still covers its names.
    # Read from the artifact, so an upload is what keeps it true.
    resource.spec = {**resource.spec, "domains": details["domains"]}
    # New material is new work, even when it covers exactly what the last one
    # did: a renewal is a different certificate at the same names, and the whole
    # point of uploading it is to get it installed, so the generation moves.
    resource.generation += 1
    resource.desired_fingerprint = desired_fingerprint(
        resource.kind,
        resource.spec,
        enabled=resource.enabled,
        targets=delivery_targets(),
        resource_key=resource.key,
    )
    # A renewal at the same names moves no field anyone set, so its row says it.
    say_on_save(resource, f"Certificate uploaded for {', '.join(details['domains'])}")
    resource.save(update_fields=("spec", "generation", "desired_fingerprint", "updated_at"))
    return {
        "ok": True,
        "resource": resource.key,
        # Everything except the material itself. The caller uploaded it, so it
        # learns nothing by being told it back, and a response is the easiest
        # place for a secret to end up somewhere it was not meant to go.
        "fingerprint_sha256": details["fingerprint_sha256"],
        "not_after": iso(details["not_after"]),
        "domains": details["domains"],
        "message": f"Stored a certificate for {ended(', '.join(details['domains']))} {APPLIES_SHORTLY}",
    }


def material_for(key: str) -> dict[str, Any]:
    """The certificate and its key still sealed, for the controller that is
    about to install it and alone can open the key."""

    try:
        material = CertificateMaterial.objects.get(resource__key=key)
    except CertificateMaterial.DoesNotExist as exc:
        raise CertificateError("No certificate is stored for that record.") from exc
    return {
        "fullchain": material.fullchain,
        "domains": list(material.domains or ()),
        "slots": sealed_slots(key),
    }


@MESSAGE
class Material(TypedDict):
    """A stored certificate's material, released only to the controller applying it. Its secrets cross sealed."""

    fullchain: str
    """The certificate and its chain, PEM-encoded, which are public."""
    domains: list[str]
    slots: dict[str, Annotated[str, Field(pattern=r"^hq2\.")]]
    """Each secret the resource holds, by slot, sealed to the controller: only the controller opens one, and only for
    this resource and slot.
    """
