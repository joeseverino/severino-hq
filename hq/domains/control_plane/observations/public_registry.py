"""Readings HQ takes itself from the keyless public registries.

RDAP, an image registry's public tags and the attestations published beside an
image, the releases and advisories an image's own repository publishes, and
OSV's vulnerability database need no credential, so HQ reads them rather than a
controller, after a page rather than during one, and stores them through the
same ingest as a sweep.
"""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

lazy from hq.platform.application.labels import short_digests

from ..names import normalized_hostname, organization_name
from .contract import ObservationRecord, ObservationSpec, Stamp

ADDRESS_KIND = "registry.address"
DOMAIN_KIND = "registry.domain"
IMAGE_KIND = "registry.image"
UPSTREAM_KIND = "registry.upstream"
DIGEST_KIND = "registry.digest"
VULNERABILITY_KIND = "registry.vulnerabilities"

REVERSE_DNS_KIND = "dns.reverse"

# The keyless RDAP service, through which who holds an address or a domain is read.
RDAP = "rdap"
# The keyless public resolver, through which an address's reverse DNS is read.
PUBLIC_DNS = "public_dns"


class AddressHolderRecord(ObservationRecord):
    address: str
    # The organization the allocation names, and the network's own name: an
    # RDAP answer as ``lookup.allocation_of`` keeps it.
    organization: str = ""
    name: str = ""
    handle: str = ""
    country: str = ""
    type: str = ""
    range: str = ""
    prefixes: tuple[str, ...] = ()
    read_at: Stamp = None
    unread: str = ""


class ReverseDnsRecord(ObservationRecord):
    address: str
    # The names its PTR records give it, its reverse DNS name, and the
    # resolver that answered; ``note`` is what the resolver said beside them.
    hostnames: tuple[str, ...] = ()
    arpa: str = ""
    resolver: str = ""
    note: str = ""
    read_at: Stamp = None
    unread: str = ""


class DomainRegistrationRecord(ObservationRecord):
    domain: str
    registrar: str = ""
    registered_at: Stamp = None
    expires_at: Stamp = None
    status: tuple[str, ...] = ()
    read_at: Stamp = None
    unread: str = ""


class PublishedImageRecord(ObservationRecord):
    # ``registry/repository``: every tag of one image.
    image: str
    # The tags that carry a version, which are the only ones a version is
    # compared with.
    tags: tuple[str, ...] = ()
    # ``{tag: sha256:…}`` for each running tag and the newest tag of its shape:
    # what an upgrade would pin, and whether a running tag has moved since.
    digests: dict[str, str] = {}
    # Tags whose digest could not be read, which makes the image due again.
    unresolved: tuple[str, ...] = ()
    # The references running when it was read: once a container runs another
    # (an upgrade applied), the image is due again.
    references: tuple[str, ...] = ()
    # What the image says about itself in its build labels: the repository it
    # is built from, the commit and the version.
    source: str = ""
    revision: str = ""
    version: str = ""
    read_at: Stamp = None
    unread: str = ""


class UpstreamReleasesRecord(ObservationRecord):
    # ``owner/repository`` on GitHub, as an image names its source.
    repository: str
    url: str = ""
    # Newest first: ``{tag, url, published_at}``, prereleases left out.
    releases: tuple[dict[str, Any], ...] = ()
    # Published security advisories: ``{id, severity, summary, url,
    # published_at, vulnerabilities: [[vulnerable range, patched versions]]}``.
    advisories: tuple[dict[str, Any], ...] = ()
    read_at: Stamp = None
    unread: str = ""


class ProvenanceRecord(ObservationRecord):
    # The in-toto predicate the publisher attached, as it states it: unsigned,
    # so a statement of how it was built rather than proof of it.
    format: str = ""
    source: str = ""
    revision: str = ""
    builder: str = ""
    finished_at: Stamp = None
    # What it was built on, ``pkg:docker/…`` with its digest.
    materials: tuple[str, ...] = ()


class DigestRecord(ObservationRecord):
    # ``registry/repository@sha256:…``: one image at one digest, which never
    # changes, so this is read once.
    digest: str
    image: str = ""
    # The linux/amd64 manifest the attestations are about.
    platform_digest: str = ""
    # Package URLs from the SBOM the publisher attached, when it attached one.
    packages: tuple[str, ...] = ()
    # Those of them its Go binaries were built as: what it is built from,
    # versioned by the commit it was built at.
    main: tuple[str, ...] = ()
    sbom: str = ""
    provenance: ProvenanceRecord | None = None
    read_at: Stamp = None
    unread: str = ""


class VulnerabilityFinding(ObservationRecord):
    id: str
    package: str = ""
    installed: str = ""
    # Versions of the package the advisory names as fixed, when it names any.
    fixed: tuple[str, ...] = ()
    severity: str = ""
    summary: str = ""
    aliases: tuple[str, ...] = ()
    url: str = ""
    modified: Stamp = None


class VulnerabilitiesRecord(ObservationRecord):
    # The digest the packages were read from, as ``DigestRecord`` names it.
    digest: str
    # How many packages were checked, and what matched.
    checked: int = 0
    findings: tuple[VulnerabilityFinding, ...] = ()
    # Ids whose detail is still to be read, which makes the digest due again.
    unresolved: tuple[str, ...] = ()
    read_at: Stamp = None
    unread: str = ""


def _address(record: Mapping[str, Any]) -> tuple[str, ...]:
    address = str(record.get("address", "") or "").strip()
    return (address,) if address else ()


def _domain(record: Mapping[str, Any]) -> tuple[str, ...]:
    domain = normalized_hostname(record.get("domain"))
    return (domain,) if domain else ()


# How long each reading stands, by how fast what it reads changes: who holds
# an address or registers a domain moves in years; a tag, a release or a
# vulnerability can land any day. A digest's records never change, so its
# reading stands for the day's check that every running digest is held.
_DAY = timedelta(days=1)
_WEEK = timedelta(days=7)

OBSERVATIONS: tuple[ObservationSpec, ...] = (
    ObservationSpec(
        ADDRESS_KIND,
        RDAP,
        "Address owner",
        AddressHolderRecord,
        addresses=_address,
        title=lambda record: organization_name(str(record.get("organization") or record.get("name") or "")),
        relation="On the network of",
        facet="network",
        read_by="hq",
        every=_WEEK,
    ),
    # Read when a person looks an address up, never on the registry's clock:
    # asking again spends a stranger's rate limit and tells them which
    # addresses HQ cares about.
    ObservationSpec(
        REVERSE_DNS_KIND,
        PUBLIC_DNS,
        "Reverse DNS",
        ReverseDnsRecord,
        title=lambda record: str(record.get("address", "")),
        relation="Reverse DNS of",
        read_by="hq",
        every=_WEEK,
        on_open="when an address is looked up",
    ),
    ObservationSpec(
        DOMAIN_KIND,
        RDAP,
        "Domain registration",
        DomainRegistrationRecord,
        hostnames=_domain,
        title=lambda record: organization_name(str(record.get("registrar") or "")),
        relation="Registered through",
        facet="registration",
        expires=lambda record: str(record.get("expires_at", "")),
        read_by="hq",
        every=_WEEK,
    ),
    ObservationSpec(
        IMAGE_KIND,
        "image_registry",
        "Published image",
        PublishedImageRecord,
        title=lambda record: str(record.get("image", "")),
        relation="Published as",
        read_by="hq",
        every=_DAY,
    ),
    ObservationSpec(
        UPSTREAM_KIND,
        "upstream",
        "Upstream releases",
        UpstreamReleasesRecord,
        title=lambda record: str(record.get("repository", "")),
        relation="Built from",
        read_by="hq",
        every=_DAY,
    ),
    ObservationSpec(
        DIGEST_KIND,
        "image_registry",
        "Image signatures",
        DigestRecord,
        title=lambda record: short_digests(str(record.get("digest", ""))),
        relation="Attested as",
        read_by="hq",
        every=_DAY,
    ),
    ObservationSpec(
        VULNERABILITY_KIND,
        "osv",
        "Known vulnerabilities",
        VulnerabilitiesRecord,
        title=lambda record: short_digests(str(record.get("digest", ""))),
        relation="Checked against",
        read_by="hq",
        every=_DAY,
    ),
)
