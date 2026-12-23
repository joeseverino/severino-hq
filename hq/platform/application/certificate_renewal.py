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
from typing import Any
from uuid import UUID

from django.db.models import OuterRef, Subquery

from hq.domains.control_plane.models import OPERATION_LAPSE, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE, CERTIFICATE_KIND

from .action_links import Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .certificate_expiry import RENEW, SERIOUS_DAYS
from .derivations import as_of
from .entity_links import record_name
from .expiry import days_until, renewal_opens_at, renewal_window
from .findings.steps import Do, Yours
from .freshness import record_age
from .labels import capfirst, dotted, lower_first
from .moments import expiry_words, moment
from .projection import projected
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec
lazy from .certificates import certificate_expires, served
lazy from .work_runs import run_url, standings

# The authority HQ issues each certificate through, which renews it.
_AUTHORITY = CERTIFICATE.issued_by


@dataclass(frozen=True)
class Certificate:
    """A certificate HQ issues, as its record holds it."""

    record: ManagedResource

    @property
    def name(self) -> str:
        return record_name(self.record.kind, self.record.spec or {}, self.record.key)

    @property
    def covers(self) -> tuple[str, ...]:
        return tuple((self.record.spec or {}).get("domains", ()))

    @cached_property
    def expires(self) -> datetime | None:
        return certificate_expires(self.record)

    @property
    def window(self) -> int:
        """The days before it expires that its renewal is due."""

        return renewal_window(self.record.spec or {})

    @property
    def opens(self) -> datetime | None:
        """When its renewal is due: its window's first moment."""

        return renewal_opens_at(self.expires, self.window) if self.expires else None

    @property
    def asked(self) -> tuple[OperationRequest, Standing] | None:
        """The renewal last asked of it, by the controller inside its window
        or by a person, and its run."""

        return _renewals().get(self.record.pk)

    @property
    def renewal(self) -> OperationRequest | None:
        return self.asked[0] if self.asked else None

    @property
    def renewed(self) -> bool:
        """Whether HQ's own renewal issued the certificate it holds: one that
        succeeded and ended after the certificate's first valid moment, which
        an authority sets no later than its issue."""

        held = served(self.record)
        renewal, issued = self.renewal, moment(held.not_before) if held else None
        return (
            renewal is not None
            and renewal.state == OperationRequest.State.SUCCEEDED
            and issued is not None
            and renewal.completed_at is not None
            and renewal.completed_at >= issued
        )


@projected
def _renewals() -> dict[UUID | None, tuple[OperationRequest, Standing]]:
    """Each certificate's newest renewal and its run, by the certificate's id."""

    renewals = OperationRequest.objects.filter(action=OperationRequest.Action.RENEW)
    newest = renewals.filter(resource=OuterRef("resource")).order_by("-created_at").values("pk")[:1]
    newest_runs = renewals.filter(pk=Subquery(newest)).select_related("resource")
    # A taken renewal is seen lost once its lease runs out.
    now = as_of(OPERATION_LAPSE, newest_runs)
    found = list(newest_runs)
    return {each.resource_id: (each, run) for each, run in zip(found, standings(found, now), strict=True)}


def _issued(certificate: Certificate) -> Read:
    held = served(certificate.record)
    if held is None or certificate.expires is None:
        return Read(Standing(IDLE, word="Not read yet"))
    by = f"By {held.issuer}" if held.issuer else ""
    renewal = certificate.renewal if certificate.renewed else None
    said = str(dotted("Renewed by HQ", lower_first(by))) if renewal else by
    url = run_url(str(renewal.pk)) if renewal else ""
    return Read(Standing(DONE, said, word="Issued", url=url, ended=moment(held.not_before)))


def _renewal(certificate: Certificate) -> Read | None:
    if certificate.expires is None or certificate.opens is None:
        return None
    days = days_until(certificate.expires)
    serious = days <= SERIOUS_DAYS.value
    # A renewal asked inside its window stands as its run does until it ends
    # well, which moves the window on, or until the serious days are left.
    newest = certificate.asked
    asked = newest[1] if newest and newest[0].created_at >= certificate.opens else None
    if asked is not None and asked.state != DONE and not serious:
        return Read(asked, yours=asked.state == FAILED)
    url = asked.url if asked is not None and asked.state != DONE else ""
    # Until its window opens it waits for it, and the person cannot ask for it.
    word = "Not run" if serious else "Due"
    standing = Standing(
        FAILED if serious else QUEUED,
        capfirst(expiry_words(certificate.expires)),
        since=certificate.opens,
        word=word,
        url=url,
    )
    # Inside its window HQ asks for it itself; the person's only once it has not run in time.
    return Read(standing, yours=serious, until=certificate.opens)


DUE = Finds(
    "certificate-renewal",
    "Certificate renewals due",
    remedy=Yours(
        Do("Renew it from its page, or read there why its renewal failed.", label="Renew"),
        "Only its authority issues the new certificate.",
    ),
    clears="the renewal issues a new certificate",
    under_way="a certificate HQ renews is inside its renewal window",
    failed=f"its renewal failed, or has not run with {SERIOUS_DAYS} left",
    waiting=False,
    # Its expiry says how the certificate stands, however old the reading.
    subsumes=("resource-unchecked",),
)

ISSUED = StepSpec("Issued", _issued, _AUTHORITY, asked=RENEW)
RENEWAL = StepSpec("Renewal", _renewal, _AUTHORITY, waiting="Once it is issued", takes=RENEW, finds=DUE)

# The example estate's one certificate HQ issues.
_CERTIFICATE = "wildcard-example-com"

RENEWALS = SequenceSpec(
    "certificate_renewal",
    (ISSUED, RENEWAL),
    about=lambda certificate: f"Renewal of {certificate.name}",
    subject=lambda filed: Certificate(filed.record),
    stands_on=lambda certificate: (record_age(certificate.record),),
    record=CERTIFICATE_KIND,
    finds=DUE,
    explains=frozenset({"ExpiringSoon"}),
    press=lambda _certificate: Press(RENEW),
    examples={
        "due": Example("standard", _CERTIFICATE, RENEWAL, QUEUED, row="waiting"),
        "waiting": Example("certificate-waiting", _CERTIFICATE, RENEWAL, IDLE),
        "not-run": Example("certificate-overdue", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="run"),
        "renewing": Example("certificate-renewing", _CERTIFICATE, RENEWAL, RUNNING, row="waiting"),
        "stuck": Example("certificate-renewal-stuck", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="run"),
        "failed": Example("certificate-renewal-failed", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="run"),
        # Renewed, it waits for its next window.
        "renewed": Example("certificate-renewed", _CERTIFICATE, RENEWAL, IDLE),
    },
)

RULES = RENEWALS.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the estate's certificates declare."""

    return (RENEWALS,)
