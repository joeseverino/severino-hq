"""What HQ knows of a certificate it issues, from what its last apply reported."""

from datetime import datetime
from typing import Any

from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND, TLSCertificateStatus
from hq.domains.control_plane.providers import reported

from .moments import moment


def served(resource: Any) -> TLSCertificateStatus | None:
    """What every place served of a certificate HQ issues when last read, or
    None before that and for a record of any other kind."""

    return reported(resource, TLSCertificateStatus) if resource.kind == CERTIFICATE_KIND and resource.status else None


def certificate_expires(resource: Any) -> datetime | None:
    """When the certificate ``resource`` declares expires, as served. None while unknown."""

    found = served(resource)
    return moment(found.not_after) if found else None
