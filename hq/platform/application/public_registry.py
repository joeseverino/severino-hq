"""Readings HQ takes itself from the keyless public registries.

RDAP, an image registry's tags, labels and attestations, the releases and
advisories of the GitHub repository an image is built from, and OSV need no
credential, so HQ reads them rather than a controller. ``refresh`` is the
scheduled ``registry.refresh`` job; pages read what it stores through
``application.facts`` and never wait on a registry (docs/Derived-Facts.md#readings-hq-takes-itself).
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from hq.domains.control_plane.dns_lookup import (
    LookupNotFound,
    domain_registry,
    registry,
)
from hq.domains.control_plane.names import is_hostname
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.public_registry import (
    ADDRESS_KIND,
    DIGEST_KIND,
    DOMAIN_KIND,
    IMAGE_KIND,
    RDAP,
    UPSTREAM_KIND,
    VULNERABILITY_KIND,
    AddressHolderRecord,
    DigestRecord,
    DomainRegistrationRecord,
    LookedUp,
    PublishedImageRecord,
    UpstreamReleasesRecord,
    VulnerabilitiesRecord,
)
from hq.platform.application.url_query import with_query
from hq.platform.core.errors import UpstreamUnavailable
from hq.platform.core.network import host_of
lazy from hq.domains.control_plane.observations.portainer import (
    ContainerRecord,
    ImageRecord,
)

from . import reading_due
from .facts import Subject, kept_by, readings, records_of, stored_snapshot
from .freshness import cadence
from .lookup import allocation_of, entity_name
from .moments import moment
from .projection import shared_until_written
from .reach import is_public, public_label
from .reading_due import Taken
from .security import Capability, Principal
lazy from . import osv, services, zones
lazy from .app_updates import app_updates, held_of, plan_for
lazy from .attestations import reduce
lazy from .containers.running import aim_of, containers
lazy from .dependency_updates import ring_runs
lazy from .github_public import get
lazy from .images import ImageRef, newer, version
lazy from .infrastructure import declared_machines
lazy from .inventory import record_inventory
lazy from .oci_registry import RegistryPrivate, RegistryReadError, attestations, digest_of, labels, tags
lazy from .osv import OSVReadError, finding
lazy from .tailnet import devices
lazy from .web_addresses import https_url

# What a digest carries never changes, so a record of one is never read again.
_UNCHANGING = frozenset({DIGEST_KIND})
LOOKUPS_PER_REFRESH = 16
# GitHub allows 60 anonymous reads an hour, shared with Watching; each
# repository costs two.
UPSTREAMS_PER_REFRESH = 8
UPSTREAM_RELEASES = 10
# Each vulnerability's detail is read once and kept until OSV modifies it.
DETAILS_PER_REFRESH = 400


def public_address(value: str) -> str:
    """The address, normalized, when it is routable on the public internet."""

    try:
        parsed = ip_address(host_of(value))
    except ValueError:
        return ""
    return str(parsed) if is_public(str(parsed)) else ""


def wanted_addresses() -> tuple[str, ...]:
    """Public addresses a service is served from, a machine is declared at, or a
    machine's tailnet client reports."""

    found = {
        public_address(service.origin.address) for service in services.service_catalog() if service.origin is not None
    }
    for machine in declared_machines():
        found.update(public_address(str(item)) for item in machine.get("addresses") or ())
    # Already filtered to public addresses by the reach ranges.
    for device in devices().values():
        found.update(device.public_addresses)
    return tuple(sorted(address for address in found if address))


def holders(addresses) -> dict[str, str]:
    """Who holds each public address, from the stored registry reading."""

    index = readings()
    found = {}
    for address in addresses:
        holder = next(
            (item.title for item in index.about(Subject.of(addresses=(address,)), kinds=(ADDRESS_KIND,)) if item.title),
            "",
        )
        found[address] = holder
    return found


def public_endpoints(addresses) -> tuple[tuple[str, str], ...]:
    """``(address, holder)`` with each IPv6 address folded into its /64, once.

    A client rotates IPv6 privacy addresses inside one /64; the prefix is the
    stable fact. The holder is the first one read for any address it folds.
    """

    held = holders(addresses)
    shown: dict[str, str] = {}
    for address in addresses:
        label = public_label(address)
        if label and not shown.get(label):
            shown[label] = held.get(address, "")
    return tuple(shown.items())


def wanted_domains() -> tuple[str, ...]:
    return tuple(name for name in zones.zone_names() if is_hostname(name))


def read_address(address: str, allocations: Callable[..., dict] = registry) -> dict[str, Any]:
    return {"address": address, **allocation_of(allocations(address))}


def read_domain(domain: str, registrations: Callable[..., dict] = domain_registry) -> dict[str, Any]:
    held = registrations(domain)
    events = {
        str(event.get("eventAction", "")): str(event.get("eventDate", ""))
        for event in held.get("events") or ()
        if isinstance(event, dict)
    }
    return {
        "domain": domain,
        "registrar": entity_name(held, "registrar"),
        "registered_at": events.get("registration", ""),
        "expires_at": events.get("expiration", ""),
        "status": [str(item) for item in held.get("status") or () if item],
    }


def wanted_images() -> dict[str, tuple[str, ...]]:
    """``{registry/repository: the references running}`` for every image a container runs."""

    pulled_as = _tags_pulled_as()
    # An image built on its host is in no registry, so none is asked for it.
    local = {(item.running.host, item.running.name) for item in containers() if item.standing.built_here}
    found: dict[str, set[str]] = {}
    for record in records_of(ContainerRecord):
        image = ImageRef.parse(record.image)
        if image is None or (record.host, record.name) in local:
            continue
        pulled = pulled_as.get((record.host, record.name), ())
        found.setdefault(image.name, set()).update((record.image, *_tags_of_untagged(image, pulled)))
    return {name: tuple(sorted(references)) for name, references in sorted(found.items())}


def _tags_pulled_as() -> dict[tuple[str, str], list[str]]:
    """The tags each container's image was pulled as, by ``(machine, container)``."""

    pulled_as: dict[tuple[str, str], list[str]] = {}
    for pulled in records_of(ImageRecord):
        for user in pulled.containers:
            pulled_as.setdefault((pulled.host, user.container), []).extend(pulled.tags)
    return pulled_as


def _tags_of_untagged(image: ImageRef, pulled: Iterable[str]) -> tuple[str, ...]:
    """The tags of the same image a reference pinned by digest alone was pulled
    as: it names no tag, so the machine's copy says which, and that tag's
    digest can be read too."""

    if image.tag:
        return ()
    return tuple(
        tagged
        for tagged in pulled
        if (named := ImageRef.parse(tagged)) is not None and named.name == image.name and named.tag
    )


def wanted_upstreams() -> tuple[str, ...]:
    """``owner/repository`` for every GitHub repository a running image is
    built from, however that is known (``application.containers.running.source_of``)."""

    return tuple(sorted({item.standing.upstream for item in containers() if item.standing.upstream}))


def wanted_digests() -> tuple[str, ...]:
    """``registry/repository@sha256:…`` for what runs, what its tag names now,
    what its update moves it to, what it was built on where that one's
    packages stand for its own, and what each open update or held branch of
    an app pins: every digest a page compares."""

    found = set()
    for item in containers():
        standing = item.standing
        held = held_of(item)
        plan = plan_for(item)
        aimed = plan.target_digest if plan is not None else ""
        for digest in (standing.digest, standing.moved_to, aimed, held[1].digest if held else ""):
            if digest and standing.image.name:
                found.add(f"{standing.image.name}@{digest}")
        if standing.base is not None:
            found.add(f"{standing.base.name}@{standing.base.digest}")
    found.update(f"{pin.after.name}@{pin.digest}" for update in app_updates() for pin in update.pins if pin.digest)
    return tuple(sorted(found))


def wanted_vulnerabilities() -> tuple[str, ...]:
    """The digests whose publisher attached a package list to check."""

    wanted = set(wanted_digests())
    return tuple(sorted(each.digest for each in records_of(DigestRecord) if each.digest in wanted and each.packages))


def read_image(name: str, references: tuple[str, ...]) -> dict[str, Any]:
    """The image's version tags and build labels, and the digest behind each
    running tag and the newest tag of the same shape: what an upgrade would pin."""

    images = [image for image in (ImageRef.parse(reference) for reference in references) if image is not None]
    if not images:
        raise LookupNotFound(f"{name} names no image.")
    try:
        listed = [tag for tag in tags(images[0]) if version(tag) and not tag.startswith("sha256-")]
    except RegistryPrivate as exc:
        raise LookupNotFound(str(exc)) from exc
    try:
        built = labels(images[0])
    except RegistryReadError:
        # The tags are the reading; the labels only add where it came from.
        built = {}
    wanted = {image.tag for image in images if image.tag}
    wanted |= {newer(tag, listed)[0] for tag in list(wanted) if newer(tag, listed)}
    digests = {}
    unresolved = []
    for tag in sorted(wanted):
        try:
            digests[tag] = digest_of(images[0], tag)
        except RegistryReadError:
            digests[tag] = ""
        if not digests[tag]:
            unresolved.append(tag)
    return {
        "image": name,
        "tags": listed,
        "digests": digests,
        "unresolved": unresolved,
        "references": list(references),
        "source": built.get("org.opencontainers.image.source", ""),
        "revision": built.get("org.opencontainers.image.revision", ""),
        "version": built.get("org.opencontainers.image.version", ""),
    }


def read_digest(key: str) -> dict[str, Any]:
    """The SBOM and provenance attached to one digest, reduced to what HQ uses."""

    image = ImageRef.parse(key)
    if image is None or not image.digest:
        raise LookupNotFound(f"{key} names no digest.")
    try:
        attached = attestations(image, image.digest)
    except RegistryPrivate as exc:
        raise LookupNotFound(str(exc)) from exc
    return {
        "digest": key,
        "image": image.name,
        "platform_digest": attached["platform_digest"],
        **reduce(attached["statements"]),
    }


def vulnerability_reader(budget: int = DETAILS_PER_REFRESH) -> Callable[[str], dict[str, Any]]:
    """A reader for ``registry.vulnerabilities`` that reads each detail once.

    A finding already held that OSV has not modified since is kept as it is.
    The budget is shared by every digest one refresh reads, and what it leaves
    is read soon after.
    """

    kept = {
        (item.id, item.package, item.installed): item
        for record in records_of(VulnerabilitiesRecord)
        for item in record.findings
    }
    packages = {each.digest: (each.packages, each.main) for each in records_of(DigestRecord)}
    remaining = [budget]
    # One vulnerability of a source package is against each package built from it.
    details: dict[str, Mapping[str, Any]] = {}

    def one(identifier: str, modified: str, purl: str) -> tuple[Mapping[str, Any], bool]:
        bare = finding({"id": identifier}, purl, modified)
        held = kept.get((identifier, bare["package"], bare["installed"]))
        if held is not None and held.modified == moment(modified):
            return held.stored(), True
        if identifier not in details:
            if remaining[0] <= 0:
                return {**bare, "modified": ""}, False
            remaining[0] -= 1
            try:
                details[identifier] = osv.detail(identifier)
            except OSVReadError:
                return {**bare, "modified": ""}, False
        return finding(details[identifier], purl, modified), True

    def read(key: str) -> dict[str, Any]:
        checked, found = osv.matches(*packages.get(key, ((), ())))
        findings, unresolved = [], []
        for purl, ids in found.items():
            for identifier, modified in ids:
                shaped, complete = one(identifier, modified, purl)
                findings.append(shaped)
                if not complete:
                    unresolved.append(identifier)
        return {"digest": key, "checked": checked, "findings": findings, "unresolved": sorted(set(unresolved))}

    return read


def _github_link(value: Any) -> str:
    """A link GitHub gave, kept only when it is a GitHub page: it becomes an href."""

    url = https_url(value)
    return url if urlsplit(url).hostname == "github.com" else ""


def read_upstream(repository: str) -> dict[str, Any]:
    releases, advisories = _upstream_pages(repository)
    return {
        "repository": repository,
        "url": f"https://github.com/{repository}",
        "releases": [_release(item) for item in releases or () if _is_published_release(item)],
        "advisories": [_advisory(item) for item in advisories or () if isinstance(item, dict)],
    }


def _upstream_pages(repository: str) -> tuple[Any, Any]:
    """GitHub's releases and published advisories for ``repository``, None for
    a page it does not have."""

    releases = get(with_query(f"/repos/{repository}/releases", {"per_page": UPSTREAM_RELEASES}), missing_ok=True)
    advisories = get(f"/repos/{repository}/security-advisories?state=published&per_page=100", missing_ok=True)
    if releases is None and advisories is None:
        raise LookupNotFound(f"GitHub has no public repository {repository}.")
    return releases, advisories


def _is_published_release(item: Any) -> bool:
    return (
        isinstance(item, dict) and bool(item.get("tag_name")) and not item.get("prerelease") and not item.get("draft")
    )


def _release(item: Mapping[str, Any]) -> dict[str, str]:
    return {
        "tag": str(item.get("tag_name") or ""),
        "url": _github_link(item.get("html_url")),
        "published_at": str(item.get("published_at") or ""),
    }


def _advisory(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("cve_id") or item.get("ghsa_id") or ""),
        "severity": str(item.get("severity") or ""),
        "summary": str(item.get("summary") or ""),
        "url": _github_link(item.get("html_url")),
        "published_at": str(item.get("published_at") or ""),
        "vulnerabilities": [
            [str(entry.get("vulnerable_version_range") or ""), str(entry.get("patched_versions") or "")]
            for entry in item.get("vulnerabilities") or ()
            if isinstance(entry, dict)
        ],
    }


@dataclass(frozen=True, slots=True)
class _Source:
    """How one kind HQ reads itself is read: the subjects HQ wants of it now,
    the field its records name each by, and a reader of one subject, made for
    each run from the subjects it was handed."""

    shape: type[LookedUp]
    key: str
    wanted: Callable[[], Any]
    reader: Callable[[Any], Callable[[str], dict[str, Any]]]
    limit: int = LOOKUPS_PER_REFRESH


# In the order each depends on the one before: tags name the digests, a
# digest's provenance can name the source, and its package list is what OSV is
# asked about.
SOURCES: dict[str, _Source] = {
    ADDRESS_KIND: _Source(AddressHolderRecord, "address", wanted_addresses, lambda _: read_address),
    DOMAIN_KIND: _Source(DomainRegistrationRecord, "domain", wanted_domains, lambda _: read_domain),
    IMAGE_KIND: _Source(
        PublishedImageRecord, "image", wanted_images, lambda runs: lambda each: read_image(each, runs[each])
    ),
    DIGEST_KIND: _Source(DigestRecord, "digest", wanted_digests, lambda _: read_digest),
    UPSTREAM_KIND: _Source(
        UpstreamReleasesRecord, "repository", wanted_upstreams, lambda _: read_upstream, UPSTREAMS_PER_REFRESH
    ),
    VULNERABILITY_KIND: _Source(
        VulnerabilitiesRecord, "digest", wanted_vulnerabilities, lambda _: vulnerability_reader()
    ),
}


def _connected(kind: str) -> bool:
    return OBSERVATIONS[kind].provider != RDAP or bool(https_url(settings.SEVERINO_RDAP_ENDPOINT))


@shared_until_written()
def _list(kind: str, at: datetime) -> Any:
    """The subjects HQ wants of ``kind`` now, each with its row
    (``reading_due.sync``). An image read for other references than run now is
    asked for as of ``at``, but one its registry refused, which waits for its
    next try."""

    subjects: Any = SOURCES[kind].wanted() if _connected(kind) else ()
    reading_due.sync(kind, subjects)
    if kind == IMAGE_KIND:
        held = kept_by(PublishedImageRecord, "image")
        moved = (
            name
            for name, references in subjects.items()
            if (was := held.get(name)) and was.references and was.references != references and not was.refused_at
        )
        reading_due.ask(kind, moved, at)
    return subjects


@shared_until_written()
def list_subjects() -> None:
    """Have what HQ would read now, and holds no reading of, due at once."""

    now = timezone.now()
    for kind in SOURCES:
        _list(kind, now)


def _look_up(
    taken: Taken, key: str, read: Callable[[str], dict[str, Any]], kept: dict[str, dict[str, Any]]
) -> tuple[dict[str, datetime | None], list[str]]:
    """Read each subject ``taken`` into ``kept``, its records as they stand;
    each to try again soon, refused or answered in part, with when its service
    said to, and why each refusal was. One refused keeps the answer it has."""

    again: dict[str, datetime | None] = {}
    refusals = []
    for subject in taken.subjects:
        try:
            record = read(subject)
        except LookupNotFound as exc:
            record = {"unread": str(exc)}
        except UpstreamUnavailable as exc:
            again[subject] = exc.retry_at
            refusals.append(str(exc))
            if subject in kept and not kept[subject].get("unread"):
                kept[subject]["refused_at"] = taken.at.isoformat()
                continue
            record = {"unread": str(exc), "refused_at": taken.at.isoformat()}
        else:
            # A digest an upgrade would pin is worth the extra read.
            if record.get("unresolved"):
                again[subject] = None
        kept[subject] = {key: subject, **record, "read_at": taken.at.isoformat()}
    return again, refusals


def _refresh(kind: str, began: datetime, *, force: bool) -> bool:
    """Read what of ``kind`` is due and store it, in the run that ``began``
    then; whether there was anything to store."""

    source, connected = SOURCES[kind], _connected(kind)
    subjects = _list(kind, began)
    stored, held = stored_snapshot(kind), kept_by(source.shape, source.key)
    if force and kind not in _UNCHANGING:
        refused = {subject for subject, record in held.items() if record.refused_at or record.unread}
        reading_due.ask(kind, set(subjects) - refused, began)
    taken = reading_due.take(kind, cadence(kind).every, source.limit, began)
    kept = {subject: held[subject].stored() for subject in subjects if subject in held}
    again, refusals = _look_up(taken, source.key, source.reader(subjects), kept)
    records = [kept[subject] for subject in dict.fromkeys(subjects) if subject in kept]
    report = {"ok": True, "records": records, "unconnected": not connected}
    # Unreadable only when nothing can be said at all. One subject failing
    # while others were read before must not discard those readings: an empty
    # report would replace every image's stored reading.
    if refusals and len(refusals) == len(taken.subjects) and all(record.get("unread") for record in kept.values()):
        report = {"ok": False, "records": [], "error": refusals[0]}
    # A reading of what never changes, or of nothing, is stored again as its list
    # is checked, so its age says when HQ last checked it held all of it.
    checked = taken.listing and (kind in _UNCHANGING or not subjects)
    outdated = stored is None or stored.connected != connected or not (stored.reachable or subjects)
    store = bool(taken.subjects or held.keys() - set(subjects) or checked or outdated)
    answered = set(taken.subjects) - again.keys()
    for_good = {subject for subject in answered if kind in _UNCHANGING and not kept[subject].get("unread")}
    with transaction.atomic():
        if store:
            record_inventory({kind: report})
        reading_due.stored(taken, answered - for_good, for_good)
        reading_due.refused(taken, again)
    return store


def listed_tags() -> dict[str, frozenset[str]]:
    """Each image's version tags, as the stored registry reading lists them."""

    return {record.image: frozenset(record.tags) for record in records_of(PublishedImageRecord)}


def listed_since(before: Mapping[str, frozenset[str]]) -> dict[str, tuple[str, ...]]:
    """The tags of each image its registry lists now and did not ``before``;
    an image ``before`` holds no reading of lists none anew."""

    return {
        image: tuple(sorted(tags - before[image]))
        for image, tags in listed_tags().items()
        if image in before and tags - before[image]
    }


def _ask_releases(listed: Mapping[str, tuple[str, ...]], at: datetime) -> None:
    """Have the upstream releases of each running image read as of ``at``
    where a tag ``listed`` anew is newer than the one it runs and no release
    held is its. One whose reads fail waits for its next try."""

    behind = {
        standing.upstream
        for item in containers()
        for standing in (item.standing,)
        for tag in listed.get(standing.image.name, ())
        if standing.upstream and tag in standing.newer
        if (aim := aim_of(standing, replace(standing.image, tag=tag, digest="").reference())) and aim.release is None
    }
    reading_due.ask(UPSTREAM_KIND, behind, at, told=True)


def refresh(*, principal: Principal, force: bool = False) -> dict[str, Any]:
    """Read what is due from the public registries and store it, each kind
    before the next is listed.

    Nothing is read that is not due, so a run with nothing new costs no
    request at all. ``force`` asks for every subject again, except one refused
    or unread, which waits for its next try, and a digest's attestations,
    which cannot have changed.
    """

    # A lookup that stores what it read, so it writes inventory too.
    principal.require(Capability.LOOK_UP_PUBLIC_RECORDS, Capability.MANAGE_INFRASTRUCTURE)
    began = timezone.now()
    recorded = []
    for kind in SOURCES:
        before = listed_tags() if kind == IMAGE_KIND else None
        if _refresh(kind, began, force=force):
            recorded.append(kind)
            # A tag the image reading lists anew asks its repository's run,
            # and what its source says of the release.
            if before is not None and (listed := listed_since(before)):
                ring_runs(listed)
                _ask_releases(listed, began)
    return {"ok": True, "recorded": recorded}


# The host job that reads what is due of every reading HQ takes itself.
REFRESH = "registry.refresh"
