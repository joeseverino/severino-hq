"""A certificate HQ issues, declared as the sequence of its renewal
(``sequences.SequenceSpec``): the certificate its authority issued, then its
renewal, which waits for the window its declaration names and is due once
that opens. The controller renews it on its own inside the window, and the
person may ask for it there. Each step is read from the certificate's own
record (its ``not_after`` and ``renewal_window_days``); its node on the map
holds that record, so what the renewal raises is about the certificate."""

from dataclasses import dataclass
from datetime import datetime
from functools import cached_property

from django.utils.text import capfirst

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND

from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .certificate_expiry import SERIOUS_DAYS
from .derivations import reached
from .entity_links import record_name
from .expiry import certificate_expiry, days_until, renewal_opens_at, renewal_window
from .labels import dotted, lower_first
from .moments import expiry_words, moment, when_day
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec
lazy from .infrastructure import enabled_resources
lazy from .work_runs import run_row, run_url, standing_of

# The authority HQ issues each certificate through, which renews it.
_AUTHORITY = "acme"
RENEW = "certificate.renew"


@dataclass(frozen=True)
class Certificate:
    """A certificate HQ issues, as its record holds it."""

    record: ManagedResource

    @property
    def name(self) -> str:
        return record_name(self.record.kind, self.record.spec or {}, self.record.key)

    @cached_property
    def expires(self) -> datetime | None:
        return certificate_expiry(self.record.status)

    @property
    def window(self) -> int:
        """The days before it expires that its renewal is due."""

        return renewal_window(self.record.spec or {})

    @property
    def opens(self) -> datetime | None:
        """When its renewal is due: its window's first moment."""

        return renewal_opens_at(self.expires, self.window) if self.expires else None

    @cached_property
    def renewal(self) -> OperationRequest | None:
        """The renewal last asked of it, by the controller inside its window or by a person."""

        renewals = self.record.operations.filter(action=OperationRequest.Action.RENEW)
        return renewals.order_by("-created_at").first()

    @property
    def renewed(self) -> bool:
        """Whether HQ's own renewal issued the certificate it holds: one that
        succeeded and ended after the certificate's first valid moment, which
        an authority sets no later than its issue."""

        renewal, issued = self.renewal, moment(str((self.record.status or {}).get("not_before") or ""))
        succeeded = renewal is not None and renewal.state == OperationRequest.State.SUCCEEDED
        return succeeded and issued is not None and renewal.completed_at is not None and renewal.completed_at >= issued


def renewing() -> tuple[Certificate, ...]:
    """Each certificate HQ issues and renews, from the read every page shares."""

    return tuple(Certificate(record) for record in enabled_resources() if record.kind == CERTIFICATE_KIND)


def _issued(certificate: Certificate) -> Read:
    if certificate.expires is None:
        return Read(Standing(IDLE, word="Not read yet"))
    status = certificate.record.status or {}
    issued, issuer = moment(str(status.get("not_before") or "")), str(status.get("issuer") or "")
    by = f"By {issuer}" if issuer else ""
    renewal = certificate.renewal if certificate.renewed else None
    said = dotted("Renewed by HQ", lower_first(by)) if renewal else by
    url = run_url(str(renewal.pk)) if renewal else ""
    return Read(Standing(DONE, said, word=when_day(issued) if issued else "Done", url=url))


def _renewal(certificate: Certificate) -> Read | None:
    if certificate.expires is None or certificate.opens is None:
        return None
    # A renewal asked inside its window stands as its run does until it ends
    # well, which moves the window on.
    renewal = certificate.renewal
    if renewal is not None and renewal.created_at >= certificate.opens:
        asked = standing_of(run_row(renewal))
        if asked.state != DONE:
            return Read(asked, yours=asked.state == FAILED)
    # Until its window opens it waits for it, and the person cannot ask for it.
    days = days_until(certificate.expires)
    state = FAILED if days <= SERIOUS_DAYS.value else QUEUED
    word = "Not run" if state == FAILED else "Due"
    standing = Standing(state, capfirst(expiry_words(days)), since=certificate.opens, word=word)
    return Read(standing, yours=reached(certificate.opens), until=certificate.opens)


DUE = Finds(
    "certificate-renewal",
    "Certificate renewals due",
    operator_action="Renew it from its page, or read on its record why its renewal did not run.",
    no_help_reason="Only its authority issues the new certificate.",
    clears="the renewal issues a new certificate",
    under_way="a certificate HQ renews is inside its renewal window",
    failed=f"its renewal failed, or has not run with {SERIOUS_DAYS} left",
    waiting=False,
)

ISSUED = StepSpec("Issued", _issued, _AUTHORITY)
RENEWAL = StepSpec("Renewal", _renewal, _AUTHORITY, waiting="Once it is issued", takes=RENEW, finds=DUE)

# The example estate's one certificate HQ issues.
_CERTIFICATE = "wildcard-example-com"

RENEWALS = SequenceSpec(
    "certificate_renewal",
    (ISSUED, RENEWAL),
    about=lambda certificate: f"Renewal of {certificate.name}",
    subjects=lambda: {certificate.record.key: certificate for certificate in renewing()},
    record=CERTIFICATE_KIND,
    finds=DUE,
    explains=frozenset({"ExpiringSoon"}),
    press=lambda _certificate: RENEW,
    examples={
        "due": Example("standard", _CERTIFICATE, RENEWAL, QUEUED),
        "waiting": Example("certificate-waiting", _CERTIFICATE, RENEWAL, IDLE),
        "not-run": Example("certificate-overdue", _CERTIFICATE, RENEWAL, FAILED),
        "renewing": Example("certificate-renewing", _CERTIFICATE, RENEWAL, RUNNING),
        "failed": Example("certificate-renewal-failed", _CERTIFICATE, RENEWAL, FAILED),
        # Renewed, it waits for its next window.
        "renewed": Example("certificate-renewed", _CERTIFICATE, RENEWAL, IDLE),
    },
)

RULES = RENEWALS.rules()


def sequences() -> tuple[SequenceSpec, ...]:
    """The workflows the estate's certificates declare."""

    return (RENEWALS,)
