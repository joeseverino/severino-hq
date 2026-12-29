"""What HQ knows of a certificate it issues, from what its last apply reported."""

from datetime import datetime, timedelta
from typing import Any

from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND, CertificateRenewal, TLSCertificateStatus
from hq.domains.control_plane.providers import reported

from .moments import moment


def served(resource: Any) -> TLSCertificateStatus | None:
    """What every place served of a certificate HQ issues when last read, or
    None before that and for a record of any other kind."""

    return reported(resource, TLSCertificateStatus) if resource.kind == CERTIFICATE_KIND and resource.status else None


def decided_renewal(resource: Any) -> CertificateRenewal | None:
    """When a certificate HQ issues is due, None until the controller has decided it."""

    return CertificateRenewal.model_validate(resource.renewal) if resource.renewal else None


def served_right(held: TLSCertificateStatus) -> bool:
    """Whether each name checked was read serving the certificate, whatever server could not be asked."""

    right = {each.consumer for each in held.consumers if each.matches_expected}
    return (
        bool(held.consumers)
        and all(each.matches_expected for each in held.consumers)
        and all(not each.domain and each.consumer in right for each in held.unreachable_consumers)
    )


def places_at_fault(held: TLSCertificateStatus) -> bool:
    """Whether a place the certificate goes to could not be checked or serves
    another one, which no change of its config settles."""

    return bool(held.unreachable_consumers) or any(each.matches_expected is False for each in held.consumers)


def certificate_expires(resource: Any) -> datetime | None:
    """When the certificate ``resource`` declares expires, as served. None while unknown."""

    found = served(resource)
    return moment(found.not_after) if found else None


def certificate_life(resource: Any) -> timedelta | None:
    """How long the newest certificate served of the one ``resource`` declares is valid in all. None while unknown."""

    found = served(resource)
    issued, ends = (moment(found.not_before), moment(found.artifact_not_after)) if found else (None, None)
    return ends - issued if issued and ends else None
