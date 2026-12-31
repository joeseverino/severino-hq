"""A certificate HQ issues, declared as the sequence of its renewal
(``sequences.SequenceSpec``): the certificate its authority issued, then its
renewal, which waits until it is due. The controller decides when that is,
from the window its authority names, and renews it on its own from then on, when
the person may ask for it too. Each step is read from the certificate's own
record (its ``not_after`` and ``renewal``); its node on the map
holds that record, so what the renewal raises is about the certificate."""

from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from typing import Any
from uuid import UUID

from hq.domains.control_plane.models import OPERATION_LAPSE, ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE, CERTIFICATE_KIND
lazy from hq.platform.core.database import newest

from .action_links import Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .certificate_expiry import RENEW, SERIOUS_DAYS, SHORTER, near
from .derivations import as_of
from .entity_links import record_name
from .findings.steps import Do, Yours
from .freshness import record_age
from .labels import capfirst, dotted, lower_first
from .moments import expiry_words, moment
from .projection import projected
from .sequences import Example, Finds, Read, SequenceSpec, StepSpec
lazy from .certificates import certificate_expires, certificate_life, decided_renewal, served
lazy from .work_runs import of_run, standings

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

    @cached_property
    def opens(self) -> datetime | None:
        """When its renewal is due, as the controller decided it."""

        decided = decided_renewal(self.record)
        return moment(decided.due) if decided else None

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

    newest_runs = OperationRequest.objects.filter(
        pk__in=newest(OperationRequest, "resource", "action"), action=OperationRequest.Action.RENEW
    ).select_related("resource")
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
    return Read(replace(of_run(renewal), state=DONE, note=said, word="Issued", ended=moment(held.not_before)))


def _renewal(certificate: Certificate) -> Read | None:
    if certificate.expires is None or certificate.opens is None:
        return None
    serious = near(certificate.expires, SERIOUS_DAYS, certificate_life(certificate.record))
    # A renewal asked inside its window stands as its run does until it ends
    # well, which moves the window on, or until too little time is left.
    newest = certificate.asked
    asked = newest[1] if newest and newest[0].created_at >= certificate.opens else None
    if asked is not None and asked.state == FAILED and not serious:
        # How long is left matters most once a renewal failed.
        left = capfirst(expiry_words(certificate.expires))
        return Read(replace(asked, note=str(dotted(left, asked.note))), yours=True)
    if asked is not None and asked.state != DONE and not serious:
        return Read(asked)
    stands = asked if asked is not None and asked.state != DONE else Standing()
    # Until its window opens it waits for it, and the person cannot ask for it.
    word = "Not run" if serious else "Due"
    standing = Standing(
        FAILED if serious else QUEUED,
        capfirst(expiry_words(certificate.expires)),
        since=certificate.opens,
        word=word,
        url=stands.url,
        run=stands.run,
    )
    # Inside its window HQ asks for it itself; the person's only once it has not run in time.
    return Read(standing, yours=serious, until=certificate.opens)


DUE = Finds(
    "certificate-renewal",
    "Certificate renewals due",
    remedy=Yours(Do("Renew it. If its last renewal failed, the run says why.", label="Renew")),
    clears="the renewal issues a new certificate",
    under_way="a certificate HQ renews is inside its renewal window",
    failed=f"its renewal failed, or has not run with {SERIOUS_DAYS} left, {SHORTER}",
    waiting=False,
)

ISSUED = StepSpec("Issued", _issued, _AUTHORITY, asked=RENEW)
RENEWAL = StepSpec("Renewal", _renewal, _AUTHORITY, takes=RENEW, finds=DUE, until_said="Renews")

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
        "due": Example("certificate-due", _CERTIFICATE, RENEWAL, QUEUED, row="wait"),
        "waiting": Example("standard", _CERTIFICATE, RENEWAL, IDLE),
        "not-run": Example("certificate-overdue", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="do"),
        "renewing": Example("certificate-renewing", _CERTIFICATE, RENEWAL, RUNNING, row="wait"),
        "stuck": Example("certificate-renewal-stuck", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="do"),
        "failed": Example("certificate-renewal-failed", _CERTIFICATE, RENEWAL, FAILED, RENEWAL, row="do"),
        # Renewed, it waits for its next window.
        "renewed": Example("certificate-renewed", _CERTIFICATE, RENEWAL, IDLE),
    },
)

RULES = RENEWALS.rules()


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflows the estate's certificates declare."""

    return (RENEWALS,)
