"""What a provider's declarations share with HQ: why a read failed, and the
facts an observed record states about its names."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypedDict

from hq.platform.application.json_schemas import MESSAGE

from ..provider_spec import ProviderModel

# Why a provider refused a read: the credential itself (invalid, expired,
# locked out, used from a refused location), or one permission it lacks.
CREDENTIAL_REFUSAL = "credential"
PERMISSION_REFUSAL = "permission"
REFUSALS = (CREDENTIAL_REFUSAL, PERMISSION_REFUSAL)

# Why a read got no API answer at all: the address answered as something other
# than the API (a sign-in page, a web page, a redirect elsewhere), or nothing
# answered (no route, refused connection, timeout).
ADDRESS_FAILURE = "address"
NETWORK_FAILURE = "network"
# Why a part of a read is not there to read: the service does not offer it on
# this subject (its plan lacks the feature, or a setting leaves it off). A fact
# about the subject, never a read that failed.
UNOFFERED = "unoffered"
# Every cause a failed read is stored with: a refusal, or one of these.
FAILURES = (*REFUSALS, ADDRESS_FAILURE, NETWORK_FAILURE, UNOFFERED)


@dataclass(frozen=True, slots=True)
class ServedCertificate:
    """The certificate an observed record serves its names with.

    ``issuer`` is who issued it, as the provider's own code means; ``unread``
    says why the record cannot name it, and ``name`` is then empty. ``life``
    is how long it is valid in all, where its start was read, and
    ``renewed_by`` what renews it with nobody asking. ``anothers`` is whether
    it was unread because the server showed one for another name, and
    ``again`` whether the read before said why too.
    """

    hostnames: tuple[str, ...]
    name: str = ""
    expires_on: datetime | None = None
    unread: str = ""
    issuer: str = ""
    life: timedelta | None = None
    renewed_by: str = ""
    anothers: bool = False
    again: bool = False


@MESSAGE
class Landed(TypedDict):
    """What a claimed change to git says there, beside what it changes."""

    body: str
    """The description of its pull request and of its commit, in Markdown, whole: the controller adds nothing."""


class GitMerge(ProviderModel):
    """A pull request the controller merged, and the commit its merge made."""

    at: str
    number: int
    url: str
    commit: str
