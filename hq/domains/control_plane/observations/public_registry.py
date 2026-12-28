"""Readings HQ takes itself from the keyless public registries.

RDAP, an image registry's public tags and the attestations published beside an
image, the releases and advisories an image's own repository publishes, and
OSV's vulnerability database need no credential, so HQ reads them rather than a
controller, after a page rather than during one, and stores them through the
same ingest as a sweep.
"""

from datetime import timedelta
from typing import ClassVar

lazy from hq.platform.application.labels import short_digests

from ..names import organization_name
from ..works_with import WorksWith
from .contract import ObservationRecord, ObservationSpec, Stamp
from .join_keys import Address, Hostname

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


class LookedUp(ObservationRecord):
    """One subject HQ looks up itself: when it last did, and why it could not
    where that lookup was refused. One refused after it had answered keeps
    its answer, and when it was refused."""

    read_at: Stamp = None
    unread: str = ""
    refused_at: Stamp = None


class LookedUpInParts(LookedUp):
    """One whose lookup can answer in part: what is still to be read (a tag's
    digest, a vulnerability's detail), which makes it due again."""

    unresolved: tuple[str, ...] = ()


class AddressHolderRecord(LookedUp):
    address: Address
    # The organization the allocation names, and the network's own name: an
    # RDAP answer as ``lookup.allocation_of`` keeps it.
    organization: str = ""
    name: str = ""
    handle: str = ""
    country: str = ""
    type: str = ""
    range: str = ""
    prefixes: tuple[str, ...] = ()


class ReverseDnsRecord(LookedUp):
    address: str
    # The names its PTR records give it, its reverse DNS name, and the
    # resolver that answered; ``note`` is what the resolver said beside them.
    hostnames: tuple[str, ...] = ()
    arpa: str = ""
    resolver: str = ""
    note: str = ""


class DomainRegistrationRecord(LookedUp):
    domain: Hostname
    registrar: str = ""
    registered_at: Stamp = None
    expires_at: Stamp = None
    status: tuple[str, ...] = ()


class PublishedImageRecord(LookedUpInParts):
    # ``registry/repository``: every tag of one image.
    image: str
    # The tags that carry a version, which are the only ones a version is
    # compared with.
    tags: tuple[str, ...] = ()
    # ``{tag: sha256:…}`` for each running tag and the newest tag of its shape:
    # what an upgrade would pin, and whether a running tag has moved since.
    digests: dict[str, str] = {}
    # The references running when it was read: once a container runs another
    # (an upgrade applied), the image is due again.
    references: tuple[str, ...] = ()
    # What the image says about itself in its build labels: the repository it
    # is built from, the commit and the version.
    source: str = ""
    revision: str = ""
    version: str = ""


class ReleaseRecord(ObservationRecord):
    tag: str
    url: str = ""
    published_at: Stamp = None


class AdvisoryRecord(ObservationRecord):
    """A security advisory a project published against its own versions."""

    package: ClassVar[str] = ""

    id: str
    severity: str = ""
    summary: str = ""
    url: str = ""
    published_at: Stamp = None
    # Each vulnerable range with the versions that patch it.
    vulnerabilities: tuple[tuple[str, str], ...] = ()


class UpstreamReleasesRecord(LookedUp):
    # ``owner/repository`` on GitHub, as an image names its source.
    repository: str
    url: str = ""
    # Newest first, prereleases left out.
    releases: tuple[ReleaseRecord, ...] = ()
    advisories: tuple[AdvisoryRecord, ...] = ()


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


class DigestRecord(LookedUp):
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


# What is known against an image: its project's own word, or OSV's of a package.
type Vulnerability = AdvisoryRecord | VulnerabilityFinding


class VulnerabilitiesRecord(LookedUpInParts):
    # The digest the packages were read from, as ``DigestRecord`` names it.
    digest: str
    # How many packages were checked, and what matched.
    checked: int = 0
    findings: tuple[VulnerabilityFinding, ...] = ()


# How long each reading stands, by how fast what it reads changes: who holds
# an address or registers a domain moves in years; a tag, a release or a
# vulnerability can land any day. A digest's records never change, so its
# reading stands for the day's check that every running digest is held.
_DAY = timedelta(days=1)
_WEEK = timedelta(days=7)

OBSERVATIONS = (
    ObservationSpec(
        ADDRESS_KIND,
        RDAP,
        "Address owner",
        AddressHolderRecord,
        title=lambda record: organization_name(str(record.organization or record.name or "")),
        relation="On the network of",
        facet="network",
        read_by="hq",
        credential="none",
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
        title=lambda record: record.address,
        relation="Reverse DNS of",
        read_by="hq",
        credential="none",
        every=_WEEK,
        on_open="when an address is looked up",
    ),
    ObservationSpec(
        DOMAIN_KIND,
        RDAP,
        "Domain registration",
        DomainRegistrationRecord,
        title=lambda record: organization_name(record.registrar),
        relation="Registered through",
        facet="registration",
        expires=lambda record: record.expires_at,
        read_by="hq",
        credential="none",
        every=_WEEK,
    ),
    ObservationSpec(
        IMAGE_KIND,
        "image_registry",
        "Published image",
        PublishedImageRecord,
        title=lambda record: record.image,
        relation="Published as",
        read_by="hq",
        credential="none",
        every=_DAY,
    ),
    ObservationSpec(
        UPSTREAM_KIND,
        "upstream",
        "Upstream releases",
        UpstreamReleasesRecord,
        title=lambda record: record.repository,
        relation="Built from",
        read_by="hq",
        credential="none",
        every=_DAY,
    ),
    ObservationSpec(
        DIGEST_KIND,
        "image_registry",
        "Image signatures",
        DigestRecord,
        title=lambda record: short_digests(record.digest),
        relation="Attested as",
        read_by="hq",
        credential="none",
        every=_DAY,
    ),
    ObservationSpec(
        VULNERABILITY_KIND,
        "osv",
        "Known vulnerabilities",
        VulnerabilitiesRecord,
        title=lambda record: short_digests(record.digest),
        relation="Checked against",
        read_by="hq",
        credential="none",
        every=_DAY,
    ),
)

WORKS_WITH = {
    "public_registries": WorksWith(
        name="Public registries",
        reads={
            "domains": ("registry.domain",),
            "addresses": ("registry.address", "dns.reverse"),
            "images": ("registry.image", "registry.digest", "registry.upstream"),
            "vulnerabilities": ("registry.vulnerabilities",),
        },
    ),
}
