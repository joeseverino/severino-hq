"""Certificates HQ issues or is handed, and how each reaches its targets."""

import re
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from hq.platform.application.command_fields import NonEmpty, Reason, RequiredText, checked
from hq.platform.application.describe import Describe
from hq.platform.application.expiry import DEFAULT_RENEWAL_WINDOW_DAYS

from ..connection_shapes import ACME, ConnectionRef
from ..names import certificate_covers, normalized_hostname
from ..provider_spec import (
    ConnectionKind,
    ControllerVerification,
    NameContext,
    ProviderModel,
    ProviderResolutionContext,
    ProviderSpec,
    ReadoutRow,
    SharedValue,
    applies,
)

CERTIFICATE_KIND = "tls.certificate"
UPLOADED_CERTIFICATE_KIND = "tls.uploaded_certificate"


class TLSConsumerBase(ProviderModel):
    name: RequiredText = Field(max_length=160)
    verify_domains: list[str] = Field(default_factory=list)


class CaddyTLSConsumer(TLSConsumerBase):
    kind: Literal["caddy"]
    connection_ref: ConnectionRef
    certificate_directory: RequiredText = Field(max_length=500)


class NPMTLSConsumer(TLSConsumerBase):
    kind: Literal["npm"]
    connection_ref: ConnectionRef
    discover_covered_hosts: bool = False


class CPanelTLSConsumer(TLSConsumerBase):
    kind: Literal["cpanel"]
    connection_ref: ConnectionRef
    # Names whose cPanel *sites* receive the certificate. Empty means every site
    # that serves one of `verify_domains`; the controller asks the account which
    # sites those are before anything is issued.
    install_domains: list[str] = Field(default_factory=list)


type TLSConsumer = Annotated[
    CaddyTLSConsumer | NPMTLSConsumer | CPanelTLSConsumer,
    Field(discriminator="kind"),
]


class OnePasswordPublication(ProviderModel):
    """Where one certificate's facts get written, and nothing about what.

    The item and the vault are the whole of it. Which facts are published is
    decided by the adapter that publishes them and cannot be stated here: a
    declaration that could name a field could name a field worth stealing, and
    this is the one target reached with a credential that can write.
    """

    kind: Literal["onepassword"]
    name: RequiredText = Field(max_length=160)
    connection_ref: ConnectionRef
    vault: RequiredText = Field(max_length=160)
    item: RequiredText = Field(max_length=160)


# A certificate's lineage name: the directory under live/ its certificate and
# key are kept in. A shared value (``SHARED``): the controller checks the same
# pattern where the name becomes a path.
CERTIFICATE_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]*$"
CERTIFICATE_NAME_LENGTH = 160


class TLSCertificateSpec(ProviderModel):
    """One certificate HQ issues, deploys and keeps renewed.

    Everything about it is stated here: what it is called, which names it
    covers, and where it installs. Adding a name is saving the form.

    Titles and descriptions live on the model because the form is generated
    from it.
    """

    certificate_name: str = Field(
        max_length=CERTIFICATE_NAME_LENGTH,
        pattern=CERTIFICATE_NAME_PATTERN,
        title="Certificate name",
        description="Lowercase, no spaces.",
    )
    domains: Annotated[list[str], NonEmpty()] = Field(
        title="Domains",
        description=(
            "Wildcards are allowed. Each domain must be in a Cloudflare zone "
            "HQ can edit, for the Let's Encrypt DNS challenge."
        ),
    )
    install_on: Annotated[
        list[ConnectionRef],
        NonEmpty(),
        Describe(api="Where the certificate is deployed. Delivery settings are on each target."),
    ] = Field(
        title="Install it on",
    )

    renewal_window_days: Annotated[
        int,
        Describe(
            api="Days before expiry that renewal starts. HQ also renews at once if a site serves the wrong certificate."
        ),
    ] = Field(
        default=DEFAULT_RENEWAL_WINDOW_DAYS,
        ge=1,
        le=60,
        title="Renew this many days early",
    )


_DNS_NAMES = Reason("domains_dns_names", "must each be a DNS name")
_DOMAINS_ONCE = Reason("domains_once", "must name each domain once")
_CONSUMERS_ONCE = Reason("consumers_once", "must list each place it is installed once")
_CPANEL_COVERED = Reason("cpanel_names_covered", "can install on cPanel only names the certificate covers")


class ResolvedTLSCertificateSpec(ProviderModel):
    certificate_name: RequiredText = Field(max_length=160)
    domains: Annotated[list[str], NonEmpty()]
    consumers: Annotated[list[TLSConsumer], NonEmpty()]
    # Separate from the consumers, because a consumer is something that serves
    # the certificate and is checked by being connected to. These are places the
    # certificate is written *about*. Folded into the same list they would be
    # probed for a TLS handshake against a password manager, and a target that
    # cannot answer one would read as a target that failed to.
    publish_to: list[OnePasswordPublication] = Field(default_factory=list)
    renewal_window_days: int = Field(default=DEFAULT_RENEWAL_WINDOW_DAYS, ge=1, le=60)

    @field_validator("domains")
    @classmethod
    @checked
    def normalize_domains(cls, domains: list[str]) -> list[str]:
        normalized = [normalized_hostname(domain) for domain in domains]
        if any(not domain or " " in domain for domain in normalized):
            raise _DNS_NAMES.refused()
        if len(normalized) != len(set(normalized)):
            raise _DOMAINS_ONCE.refused()
        return normalized

    @model_validator(mode="after")
    @checked
    def validate_consumers(self) -> ResolvedTLSCertificateSpec:
        identities = [(consumer.kind, consumer.name) for consumer in self.consumers]
        if len(identities) != len(set(identities)):
            raise _CONSUMERS_ONCE.refused()

        covered = set(self.domains)
        for consumer in self.consumers:
            if not isinstance(consumer, CPanelTLSConsumer):
                continue
            if any(not certificate_covers(domain, covered) for domain in consumer.install_domains):
                raise _CPANEL_COVERED.refused()
        return self


class UploadedCertificateSpec(ProviderModel):
    """A certificate generated elsewhere, that HQ installs and keeps.

    Separate from ``tls.certificate`` because the lifecycle is different, not
    because the certificate is. This one cannot be renewed by HQ (the CA that
    signs it is deliberately air-gapped) so it has no renewal window and no
    automatic renew action, and pretending otherwise would put a countdown on a
    thing HQ cannot act on.
    """

    certificate_name: RequiredText = Field(
        max_length=160,
        pattern=r"^[a-z0-9][a-z0-9.-]*$",
        title="Name",
        description="The certificate's name where it is installed.",
    )
    install_on: Annotated[
        list[ConnectionRef], NonEmpty(), Describe(api="Where to deploy it. You can add more later.")
    ] = Field(
        title="Install it on",
    )
    domains: list[str] = Field(
        default_factory=list,
        title="Names it covers",
        description=("Read from the certificate on each upload. Remove names HQ should not treat as covered."),
    )


class ResolvedUploadedCertificateSpec(ProviderModel):
    certificate_name: RequiredText = Field(max_length=160)
    install_on: Annotated[list[ConnectionRef], NonEmpty()]
    consumers: Annotated[list[TLSConsumer], NonEmpty()]
    domains: list[str] = Field(default_factory=list)


class TLSObservation(ProviderModel):
    """The certificate one consumer served for one name."""

    domain: str
    not_after: str
    fingerprint_sha256: str
    issuer: str
    sans: list[str]
    consumer: str
    consumer_kind: str
    # Whether it is the certificate HQ expects, once one is expected.
    matches_expected: bool | None = None


class TLSUnreachable(ProviderModel):
    """A consumer that could not be read, and where the reading was tried."""

    consumer: str
    domain: str
    endpoint: str
    port: str
    reason: str


class NPMCertificateIdentity(ProviderModel):
    """The certificate HQ installed in Nginx Proxy Manager, by its name there."""

    nice_name: str


class PublishedFact(ProviderModel):
    """What writing a certificate's facts to one item did: written, already
    current (neither written nor a detail), or not written, for the reason
    ``detail`` says."""

    target: str
    written: bool
    fields: list[str] | None = None
    tagged: bool | None = None
    material: str = ""
    detail: str = ""


class _Installed(ProviderModel):
    """What installing a certificate left where it went: its id in Nginx Proxy
    Manager, by consumer and the last one alone, and each consumer's cPanel sites."""

    npm_certificate_id: int | None = None
    npm_certificate_identity: NPMCertificateIdentity | None = None
    npm_certificate_ids: dict[str, int] = Field(default_factory=dict)
    cpanel_sites: dict[str, list[str]] = Field(default_factory=dict)


class TLSCertificateStatus(_Installed):
    """What every consumer of a certificate HQ issues served when last read."""

    issuer: str
    not_after: str
    artifact_not_after: str
    certificate_pem: str
    verified_domains: list[str]
    consumers: list[TLSObservation]
    unreachable_consumers: list[TLSUnreachable]
    # When its authority issued the newest one served.
    not_before: str = ""
    expected_fingerprint_sha256: str = ""
    artifact_source: str = ""
    renewed_fingerprint_sha256: str = ""
    published_facts: list[PublishedFact] = Field(default_factory=list)


class UploadedCertificateStatus(_Installed):
    """An uploaded certificate as installed: its name, and the names it covers."""

    certificate_name: str
    domains: list[str]


class UploadedCertificateRemoval(ProviderModel):
    """That Nginx Proxy Manager no longer holds it."""

    removed: bool


class ServedInstead(ProviderModel):
    consumer: str
    kind: str
    domain: str
    fingerprint_sha256: str
    matches_expected: bool


class TLSVerificationEvidence(ProviderModel):
    """What each consumer served when a certificate was installed and not every one took it up."""

    expected_fingerprint_sha256: str
    consumers: list[ServedInstead]


def _delivery_target(connection_ref: str, context: ProviderResolutionContext) -> dict[str, Any]:
    for target in context.delivery_targets:
        if target.get("connection_ref") == connection_ref:
            return target
    raise ValueError(f"{connection_ref!r} is not a certificate target. Add it as one first.")


def _consumer_at(
    target: dict[str, Any],
    *,
    certificate_key: str,
    certificate_name: str,
    domains: list[str],
    names_at: Callable[[str], tuple[str, ...]] | None = None,
) -> dict[str, Any]:
    """One certificate's declaration of how it arrives at one target.

    The names to check there are derived: those the certificate covers that are
    seen landing on the target's machine, plus the declared list for what no
    sweep can see. Derivation only proposes: the controller probes each name and
    matches its fingerprint, so a wrong one shows as a mismatch, not coverage.
    """

    kind = target["kind"]
    # The target's own name is for the certificate that owns it; any other is
    # named after itself, or the second would land on top of the first.
    owns_the_name = bool(certificate_key) and (target.get("certificate_resource") == certificate_key)
    covered = set(domains)
    landing = names_at(target["connection_ref"]) if names_at else ()
    consumer = {
        "kind": kind,
        "connection_ref": target["connection_ref"],
        "name": target["name"] if owns_the_name else f"{certificate_name}-{kind}",
        "verify_domains": sorted(
            {
                *(target.get("verify_domains") or []),
                *(name for name in landing if certificate_covers(name, covered)),
            }
        ),
    }
    if kind == "caddy":
        consumer["certificate_directory"] = target["certificate_directory"]
    elif kind == "npm":
        consumer["discover_covered_hosts"] = bool(target.get("discover_covered_hosts"))
    elif kind == "cpanel":
        # Named here only if this certificate is the one the target lists them
        # for. Otherwise empty, which the controller reads as "every site that
        # serves a verified name" once it has asked the account for its sites,
        # so the install list is derived from the verify list and cannot
        # disagree with it.
        consumer["install_domains"] = list(target.get("install_domains") or []) if owns_the_name else []
    return consumer


def _publication_at(target: dict[str, Any], *, certificate_name: str) -> dict[str, Any]:
    """Where one certificate's facts are written at one 1Password target.

    The vault and the item are the target's, and that is deliberately all of it.
    Nothing here describes the content: which facts get published is the
    adapter's fixed decision, so there is no field on this shape for a
    declaration to fill in and nothing for one to redirect.
    """

    return {
        "kind": "onepassword",
        "name": f"{certificate_name}-onepassword",
        "connection_ref": target["connection_ref"],
        "vault": target["vault"],
        "item": target["item"],
    }


def _resolve_tls(authored: dict[str, Any], context: ProviderResolutionContext) -> dict[str, Any]:
    domains = list(authored["domains"])
    targets = [_delivery_target(connection_ref, context) for connection_ref in authored["install_on"]]
    consumers = [target for target in targets if target["kind"] != "onepassword"]
    if not consumers:
        # Said here rather than left to the resolved model, which would report
        # an empty list and not why it is empty. Recording a certificate is not
        # installing one, so a certificate whose only target records it has
        # nowhere to go, and nothing HQ could observe to confirm it arrived.
        raise ValueError(f"{authored['certificate_name']} has no install target. Add one that serves it.")
    return {
        "certificate_name": authored["certificate_name"],
        "domains": domains,
        "consumers": [
            _consumer_at(
                target,
                certificate_key=context.resource_key,
                certificate_name=authored["certificate_name"],
                domains=domains,
                names_at=context.names_at,
            )
            for target in consumers
        ],
        "publish_to": [
            _publication_at(target, certificate_name=authored["certificate_name"])
            for target in targets
            if target["kind"] == "onepassword"
        ],
        "renewal_window_days": authored["renewal_window_days"],
    }


# Delivery target kinds an uploaded certificate cannot go to, and why.
UPLOADED_CERTIFICATE_REFUSALS: Mapping[str, str] = frozendict(
    {
        "cpanel": (
            "Uploaded certificates cannot be installed on cPanel. It rejects certificates signed by a private CA."
        ),
        # Publishing records what a reconcile observed about a certificate HQ
        # issued; an uploaded certificate is not reconciled that way.
        "onepassword": ("Uploaded certificates cannot be recorded in 1Password. Only certificates HQ issues can."),
    }
)


def _resolve_uploaded(authored: dict[str, Any], context: ProviderResolutionContext) -> dict[str, Any]:
    consumers = []
    for connection_ref in authored["install_on"]:
        target = _delivery_target(connection_ref, context)
        refused = UPLOADED_CERTIFICATE_REFUSALS.get(target["kind"])
        if refused:
            raise ValueError(refused)
        consumer = _consumer_at(
            target,
            certificate_key=context.resource_key,
            certificate_name=authored["certificate_name"],
            domains=[],
        )
        # A private certificate covers names no public proxy host serves, so
        # verifying against everything the target covers would check it against
        # hosts it was never meant to reach.
        consumer.pop("discover_covered_hosts", None)
        consumers.append(consumer)
    return {
        "certificate_name": authored["certificate_name"],
        "install_on": authored["install_on"],
        "consumers": consumers,
        "domains": list(authored.get("domains", ())),
    }


# Each reads a *resolved* spec. A certificate's names are authored and survive a
# failed resolution, which is why an unresolvable one still reports what it
# covers; what resolution adds is where it installs.


def _certificate_name(spec: dict[str, Any]) -> str:
    # The name its form asks for, which is what a person knows it by; the
    # names it covers are its detail.
    return str(spec["certificate_name"])


def _certificate_hostnames(spec: dict[str, Any]) -> tuple[str, ...]:
    # An uploaded certificate's come from the certificate itself, read when it
    # is uploaded, so before HQ has the file it covers nothing, which is true.
    return tuple(spec.get("domains", ()))


def _certificate_readout(_spec: dict[str, Any], status: TLSCertificateStatus | None) -> tuple[ReadoutRow, ...]:
    # Compact on purpose. This readout is what a *service* page shows beside a
    # hostname, and there the question is whether this name is covered by
    # something healthy: who issued it and when it runs out. Where it is
    # installed is the certificate's own page's to list; here it made every
    # card beside it as tall as that list.
    return (ReadoutRow("Issuer", "", status.issuer if status else ""),)


def _certificate_seed(context: NameContext) -> dict[str, Any]:
    """A new certificate, started from the name that needs one.

    Only the names it covers: what to call its lineage and where to install it
    are decisions nobody can read off a hostname, and guessing either would put
    an answer in the form that looks considered and is not.
    """

    return {"domains": [context.hostname]}


def _uploaded_certificate_seed(context: NameContext) -> dict[str, Any]:
    """An uploaded certificate, named after what needs one.

    Seeding the name is the whole of what a hostname can answer here: which
    machines to install it on is a decision, and the certificate itself arrives
    as a file on the same page. It is the certificate option a name no public
    CA will sign (a `.home.arpa` service) can use.
    """

    label = re.sub(r"[^a-z0-9.-]+", "-", context.hostname.lower()).strip("-.")
    return {"certificate_name": label or "certificate"}


def _managed_certificate_applies(context: NameContext) -> str:
    """Whether Let's Encrypt could issue for this name at all.

    Issuance here is DNS-01, which means proving control by writing a record
    into the name's own zone. No zone, no proof, and no certificate: a fact
    knowable now rather than a minute later in a failed job.
    """

    if not context.swept or context.public_zone:
        return ""
    return (
        "No connected DNS account manages this name's zone, so Let's Encrypt "
        "cannot verify it. Upload a certificate instead."
    )


# What a target serves can change without HQ (a certificate replaced by
# hand, a site moved), so HQ reads every install again twice a day.
RECHECKED_EVERY = timedelta(hours=12)


CERTIFICATE = ProviderSpec(
    CERTIFICATE_KIND,
    "Issues a Let's Encrypt certificate, renews it, and installs it wherever these names are served.",
    TLSCertificateSpec,
    ResolvedTLSCertificateSpec,
    _resolve_tls,
    actions={
        "reconcile": applies(automatic=True),
        "renew": applies(
            automatic=True,
            verification=ControllerVerification(
                timeout_seconds=180,
                interval_seconds=5,
            ),
        ),
    },
    reports=dict.fromkeys(("reconcile", "renew"), TLSCertificateStatus),
    label="TLS certificate",
    stands_for=lambda key, _spec: ("certificate", key),
    applies=_managed_certificate_applies,
    connection_providers=("cloudflare_api", "ssh"),
    issued_by="acme",
    choices="hq.platform.application.provider_choices:certificate_choices",
    advanced_fields=("renewal_window_days",),
    change_effects=(
        (
            "domains",
            "Saving reissues the certificate and redeploys it to every target. Takes about a minute.",
        ),
    ),
    facet="certificate",
    readout=_certificate_readout,
    expires="hq.platform.application.certificates:certificate_expires",
    name=_certificate_name,
    hostnames=_certificate_hostnames,
    seed=_certificate_seed,
    covers=True,
    unobserved_reason=("HQ reads every install when it issues, installs or checks the certificate."),
    rechecked_every=RECHECKED_EVERY,
    removal_gap=("HQ cannot delete certificates yet, so renewals would not stop."),
)

UPLOADED_CERTIFICATE = ProviderSpec(
    UPLOADED_CERTIFICATE_KIND,
    "Installs a certificate you generated elsewhere. HQ keeps a copy so you can install it on more targets later.",
    UploadedCertificateSpec,
    ResolvedUploadedCertificateSpec,
    _resolve_uploaded,
    actions={
        "reconcile": applies(automatic=True),
        "delete": applies(),
    },
    reports={"reconcile": UploadedCertificateStatus, "delete": UploadedCertificateRemoval},
    label="Uploaded certificate",
    stands_for=lambda key, _spec: ("certificate", key),
    seed=_uploaded_certificate_seed,
    connection_providers=("ssh",),
    choices="hq.platform.application.provider_choices:uploaded_certificate_choices",
    material_capability="certificate.upload",
    facet="certificate",
    name=_certificate_name,
    hostnames=_certificate_hostnames,
    covers=True,
    expires="hq.platform.application.certificates:certificate_expires",
    unobserved_reason=("HQ stores the file and reads every install when it installs or checks the certificate."),
    rechecked_every=RECHECKED_EVERY,
)

# Declarations only: the controller half is still the core's.
DEFINITIONS = (CERTIFICATE, UPLOADED_CERTIFICATE)

# The certificate authority account certificates are issued through. Its
# account key is the whole account: a CA offers no narrower credential.
CONNECTIONS = {
    "acme": ConnectionKind(
        "ACME certificate authority",
        "coarse",
        ACME,
        create="An account at an ACME certificate authority: its directory address and a contact email.",
        create_url="https://letsencrypt.org/docs/client-options/",
        gives="Certificates for the names you serve, issued and renewed.",
    )
}


SHARED = (
    SharedValue(
        "TLSCertificateDomain",
        Annotated[
            str,
            Field(
                pattern=r"^(\*\.)?([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
            ),
        ],
        "A domain a certificate order asks for: DNS labels, optionally under one wildcard. The controller checks it "
        "again before it reaches an order or a challenge record name.",
    ),
    SharedValue(
        "TLSCertificateName",
        Annotated[str, Field(max_length=CERTIFICATE_NAME_LENGTH, pattern=CERTIFICATE_NAME_PATTERN)],
        "A certificate's lineage name: the directory under live/ its certificate and key "
        "are kept in. HQ's tls.certificate declaration validates with it and the controller "
        "checks it again where it becomes a path.",
    ),
    SharedValue(
        "TLSVerificationEvidence",
        TLSVerificationEvidence,
        "What each consumer served when a certificate was installed and not every one took it up, "
        "as the failed action's status.",
    ),
)
