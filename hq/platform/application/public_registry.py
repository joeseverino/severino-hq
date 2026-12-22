"""Readings HQ takes itself from the keyless public registries.

RDAP, an image registry's tags, labels and attestations, the releases and
advisories of the GitHub repository an image is built from, and OSV need no
credential, so HQ reads them rather than a controller. ``refresh`` is the
scheduled ``registry.refresh`` job; pages read what it stores through
``application.facts`` and never wait on a registry (docs/Derived-Facts.md#readings-hq-takes-itself).
"""

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone

from hq.domains.control_plane.dns_lookup import (
    LookupNotFound,
    LookupUnavailable,
    domain_registry,
    registry,
)
from hq.domains.control_plane.names import is_hostname
from hq.domains.control_plane.observations.public_registry import (
    ADDRESS_KIND,
    DIGEST_KIND,
    DOMAIN_KIND,
    IMAGE_KIND,
    UPSTREAM_KIND,
    VULNERABILITY_KIND,
)
from hq.platform.application.url_query import with_query
lazy from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, IMAGE_KIND as PULLED_KIND

from .facts import Subject, inventory_records, readings, record_read_at, stored_snapshot
from .freshness import RETRY_AFTER, freshness
from .locate import host_of
from .lookup import allocation_of, entity_name
from .moments import moment
from .reach import is_public, public_label
from .security import Capability, Principal
lazy from . import osv, services, zones
lazy from .app_updates import app_updates, held_of, plan_for
lazy from .attestations import reduce
lazy from .containers.running import containers
lazy from .dependency_updates import ring_runs
lazy from .github_public import GitHubReadError, get
lazy from .images import ImageRef, newer, version
lazy from .infrastructure import declared_machines
lazy from .inventory import record_inventory
lazy from .oci_registry import RegistryPrivate, RegistryReadError, attestations, digest_of, labels, tags
lazy from .osv import OSVReadError, finding
lazy from .tailnet_presence import tailnet_presence
lazy from .web_addresses import https_url

if TYPE_CHECKING:
    from hq.domains.control_plane.provider_inventory import ProviderInventory

# What a digest carries never changes, so a record of one is never read again.
_UNCHANGING = frozenset({DIGEST_KIND})
LOOKUPS_PER_REFRESH = 16
# GitHub allows 60 anonymous reads an hour, shared with Watching; each
# repository costs two.
UPSTREAMS_PER_REFRESH = 8
UPSTREAM_RELEASES = 10
# Each vulnerability's detail is read once and kept until OSV modifies it.
DETAILS_PER_REFRESH = 400


def _configured() -> bool:
    return bool(https_url(settings.SEVERINO_RDAP_ENDPOINT))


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
    for presence in tailnet_presence().values():
        found.update(presence.public_addresses)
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
    for _snapshot, record in inventory_records(CONTAINER_KIND):
        reference = str(record.get("image", "") or "")
        image = ImageRef.parse(reference)
        if image is None or (str(record.get("host", "")), str(record.get("name", ""))) in local:
            continue
        pulled = pulled_as.get((str(record.get("host", "")), str(record.get("name", ""))), ())
        found.setdefault(image.name, set()).update((reference, *_tags_of_untagged(image, pulled)))
    return {name: tuple(sorted(references)) for name, references in sorted(found.items())}


def _tags_pulled_as() -> dict[tuple[str, str], list[str]]:
    """The tags each container's image was pulled as, by ``(machine, container)``."""

    pulled_as: dict[tuple[str, str], list[str]] = {}
    for _snapshot, pulled in inventory_records(PULLED_KIND):
        for user in pulled.get("containers") or ():
            pulled_as.setdefault((str(pulled.get("host", "")), str(user.get("container", ""))), []).extend(
                str(tag) for tag in pulled.get("tags") or ()
            )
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
    what its update moves it to, and what each open update or held branch of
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
    found.update(f"{pin.after.name}@{pin.digest}" for update in app_updates() for pin in update.pins if pin.digest)
    return tuple(sorted(found))


def wanted_vulnerabilities() -> tuple[str, ...]:
    """The digests whose publisher attached a package list to check."""

    wanted = set(wanted_digests())
    return tuple(
        sorted(
            str(record.get("digest"))
            for _snapshot, record in inventory_records(DIGEST_KIND)
            if record.get("digest") in wanted and record.get("packages")
        )
    )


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
    except RegistryReadError as exc:
        raise LookupUnavailable(str(exc)) from exc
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
        # Due again on the next refresh rather than in a day: a digest an
        # upgrade would pin is worth the extra read.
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
    except RegistryReadError as exc:
        raise LookupUnavailable(str(exc)) from exc
    return {
        "digest": key,
        "image": image.name,
        "platform_digest": attached["platform_digest"],
        **reduce(attached["statements"]),
    }


def vulnerability_reader(
    kept: dict[tuple[str, str, str], Mapping[str, Any]], budget: int = DETAILS_PER_REFRESH
) -> Callable[[str], dict[str, Any]]:
    """A reader for ``registry.vulnerabilities`` that reads each detail once.

    ``kept`` is every finding already held, by ``(id, package, installed)``;
    one OSV has not modified since is kept as it is. The budget is shared by
    every digest one refresh reads, and what it leaves is read on the next.
    """

    packages = {
        str(record.get("digest")): (tuple(record.get("packages") or ()), tuple(record.get("main") or ()))
        for _snapshot, record in inventory_records(DIGEST_KIND)
    }
    remaining = [budget]

    def one(identifier: str, modified: str, purl: str) -> tuple[Mapping[str, Any], bool]:
        bare = finding({"id": identifier}, purl, modified)
        held = kept.get((identifier, bare["package"], bare["installed"]))
        if held is not None and moment(held.get("modified")) == moment(modified):
            return held, True
        if remaining[0] <= 0:
            return {**bare, "modified": ""}, False
        remaining[0] -= 1
        try:
            return finding(osv.detail(identifier), purl, modified), True
        except OSVReadError:
            return {**bare, "modified": ""}, False

    def read(key: str) -> dict[str, Any]:
        try:
            checked, found = osv.matches(*packages.get(key, ((), ())))
        except OSVReadError as exc:
            raise LookupUnavailable(str(exc)) from exc
        findings, unresolved = [], []
        for purl, ids in found.items():
            for identifier, modified in ids:
                shaped, complete = one(identifier, modified, purl)
                findings.append(shaped)
                if not complete:
                    unresolved.append(identifier)
        # Due again on the next refresh while any detail is missing.
        return {"digest": key, "checked": checked, "findings": findings, "unresolved": sorted(set(unresolved))}

    return read


def read_vulnerabilities(key: str) -> dict[str, Any]:
    """One digest's packages checked against OSV, every detail read afresh."""

    return vulnerability_reader({})(key)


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

    try:
        releases = get(with_query(f"/repos/{repository}/releases", {"per_page": UPSTREAM_RELEASES}), missing_ok=True)
        advisories = get(f"/repos/{repository}/security-advisories?state=published&per_page=100", missing_ok=True)
    except GitHubReadError as exc:
        raise LookupUnavailable(str(exc)) from exc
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


def _due(
    record: Mapping[str, Any] | None, kind: str, now: datetime | None, *, force: bool, moved: bool = False
) -> bool:
    """Whether one subject's record of ``kind`` is due to be read again:
    ``moved`` when what it was read for is no longer what runs. With no
    ``now``, only what cannot wait for the refresh's own clock is due: a
    subject never read, or read for what no longer runs. A refused read, a tag
    that did not resolve and an age past the cadence wait for the refresh's
    ``every``, so a registry that refuses HQ is not asked again each sweep."""

    if record is None:
        return True
    if now is None:
        return moved
    if record.get("unresolved"):
        return True
    read_at = record_read_at(record) or datetime.min.replace(tzinfo=now.tzinfo)
    if record.get("unread"):
        return read_at < now - RETRY_AFTER
    if moved:
        return True
    if kind in _UNCHANGING:
        return False
    return force or freshness(kind, read_at).due


def _pending(
    kind: str,
    key: str,
    subjects: Iterable[str],
    now: datetime | None,
    *,
    force: bool = False,
    runs_as: Mapping[str, tuple[str, ...]] | None = None,
) -> tuple[ProviderInventory | None, dict[str, Mapping[str, Any]], tuple[str, ...], list[str]]:
    """What HQ holds of ``kind``: the stored reading, its records by
    ``key``, the subjects wanted, and those of them due to be read now.

    ``runs_as`` names the references each subject runs as; a record read for
    others has moved. One that does not say what it was read for ages out on
    its cadence."""

    stored = stored_snapshot(kind)
    kept = {str(record.get(key, "")): record for record in (stored.records if stored is not None else ())}
    wanted = tuple(dict.fromkeys(subjects))

    def moved(subject: str) -> bool:
        if runs_as is None or subject not in kept:
            return False
        read_for = kept[subject].get("references")
        return read_for is not None and tuple(read_for) != runs_as[subject]

    due = [subject for subject in wanted if _due(kept.get(subject), kind, now, force=force, moved=moved(subject))]
    return stored, kept, wanted, due


def _report(
    kind: str,
    key: str,
    subjects: Iterable[str],
    read: Callable[[str], dict[str, Any]],
    now: datetime,
    budget: int = LOOKUPS_PER_REFRESH,
    *,
    force: bool = False,
    runs_as: Mapping[str, tuple[str, ...]] | None = None,
) -> dict[str, Any] | None:
    """One kind's payload for the ingest, or None when nothing is due.

    A reading of what never changes is still stored again once a day when
    nothing was read, so its age says when HQ last checked it held all of it.
    """

    stored, kept, wanted, due = _pending(kind, key, subjects, now, force=force, runs_as=runs_as)
    dropped = set(kept) - set(wanted)
    current = stored is not None and (
        kind not in _UNCHANGING or (stored.observed_at is not None and not freshness(kind, stored.observed_at).due)
    )
    if not due and not dropped and stored is not None and stored.reachable and current:
        return None
    answered = 0
    failures: list[str] = []
    for subject in due[:budget]:
        try:
            record = read(subject)
        except LookupNotFound as exc:
            record = {key: subject, "unread": str(exc)}
            answered += 1
        except LookupUnavailable as exc:
            failures.append(str(exc))
            record = {key: subject, "unread": str(exc)}
        else:
            answered += 1
        kept[subject] = {**record, "read_at": now.isoformat()}
    # Unreadable only when nothing can be said at all. One subject failing
    # while others were read before must not discard those readings: an empty
    # report would replace every image's stored reading.
    readable = any(not kept[subject].get("unread") for subject in wanted if subject in kept)
    if failures and not answered and not readable:
        return {"ok": False, "records": [], "error": failures[0]}
    return {"ok": True, "records": [kept[subject] for subject in wanted if subject in kept]}


def _registries(addresses, domains, allocations, registrations, now, force) -> dict[str, Any]:
    return {
        kind: report
        for kind, report in (
            (
                ADDRESS_KIND,
                _report(
                    ADDRESS_KIND,
                    "address",
                    wanted_addresses() if addresses is None else addresses,
                    lambda address: read_address(address, allocations),
                    now,
                    force=force,
                ),
            ),
            (
                DOMAIN_KIND,
                _report(
                    DOMAIN_KIND,
                    "domain",
                    wanted_domains() if domains is None else domains,
                    lambda domain: read_domain(domain, registrations),
                    now,
                    force=force,
                ),
            ),
        )
        if report is not None
    }


def _held_findings() -> dict[tuple[str, str, str], Mapping[str, Any]]:
    return {
        (str(item.get("id", "")), str(item.get("package", "")), str(item.get("installed", ""))): item
        for _snapshot, record in inventory_records(VULNERABILITY_KIND)
        for item in record.get("findings") or ()
    }


def _images(now: datetime, *, force: bool) -> list[Any]:
    """Every image reading, in the order each depends on the one before:
    tags name the digests, a digest's provenance can name the source, and
    its package list is what OSV is asked about. Each is stored before the
    next is chosen."""

    images = wanted_images()
    stages = (
        lambda: _report(
            IMAGE_KIND,
            "image",
            images,
            lambda name: read_image(name, images[name]),
            now,
            force=force,
            runs_as=images,
        ),
        lambda: _report(DIGEST_KIND, "digest", wanted_digests(), read_digest, now),
        lambda: _report(
            UPSTREAM_KIND, "repository", wanted_upstreams(), read_upstream, now, UPSTREAMS_PER_REFRESH, force=force
        ),
        lambda: _report(
            VULNERABILITY_KIND,
            "digest",
            wanted_vulnerabilities(),
            vulnerability_reader(_held_findings()),
            now,
            force=force,
        ),
    )
    recorded: list[Any] = []
    for kind, stage in zip((IMAGE_KIND, DIGEST_KIND, UPSTREAM_KIND, VULNERABILITY_KIND), stages, strict=False):
        # A tag the image reading lists anew asks its repository's run (``ring_runs``).
        listed = listed_tags() if kind == IMAGE_KIND else None
        report = stage()
        if report is not None:
            recorded.extend(record_inventory({kind: report}).get("recorded") or ())
            if listed is not None:
                ring_runs(listed)
    return recorded


def listed_tags() -> dict[str, frozenset[str]]:
    """Each image's version tags, as the stored registry reading lists them."""

    return {
        str(record["image"]): frozenset(record.get("tags") or ())
        for _snapshot, record in inventory_records(IMAGE_KIND)
        if record.get("image")
    }


def refresh(
    *,
    principal: Principal,
    addresses: Iterable[str] | None = None,
    domains: Iterable[str] | None = None,
    allocations: Callable[..., dict] = registry,
    registrations: Callable[..., dict] = domain_registry,
    force: bool = False,
) -> dict[str, Any]:
    """Read what is due from the public registries and store it.

    Nothing is read that is not due, so a run with nothing new costs no
    request at all. ``force`` reads every subject again, except a digest's
    attestations, which cannot have changed.
    """

    # A lookup that stores what it read, so it writes inventory too.
    principal.require(Capability.LOOK_UP_PUBLIC_RECORDS, Capability.MANAGE_INFRASTRUCTURE)
    now = timezone.now()
    kinds = (ADDRESS_KIND, DOMAIN_KIND)
    payload: dict[str, Any] = {}
    if _configured():
        payload.update(_registries(addresses, domains, allocations, registrations, now, force))
    else:
        payload.update({kind: {"ok": True, "records": [], "unconnected": True} for kind in kinds})
    recorded = _images(now, force=force)
    if not payload:
        return {"ok": True, "recorded": recorded}
    result = record_inventory(payload)
    return {**result, "recorded": recorded + list(result.get("recorded") or ())}


def registry_due() -> bool:
    """Whether the containers name an image or digest due before the
    refresh's own clock (``_due`` with no ``now``). A digest of an image whose
    registry refused HQ is refused as its image was."""

    images = wanted_images()
    _, read_images, _, due = _pending(IMAGE_KIND, "image", images, None, runs_as=images)
    refused = {name for name, record in read_images.items() if record.get("unread")}
    digests = (digest for digest in wanted_digests() if digest.partition("@")[0] not in refused)
    return bool(due or _pending(DIGEST_KIND, "digest", digests, None)[3])


# The host job that reads what is due of every reading HQ takes itself.
REFRESH = "registry.refresh"

# The HQ-side reader for each reading HQ takes itself; see ``read_by``.
READERS: dict[str, Callable[..., dict[str, Any]]] = {
    ADDRESS_KIND: read_address,
    DOMAIN_KIND: read_domain,
    IMAGE_KIND: read_image,
    UPSTREAM_KIND: read_upstream,
    DIGEST_KIND: read_digest,
    VULNERABILITY_KIND: read_vulnerabilities,
}
