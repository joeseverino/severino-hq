"""Every running container, its upgrade and each open update of its app, as
registered read resources.

The containers page's own answer (``application.containers.running``), projected to
JSON, so an agent asks the same question the page does and gets the same
answer: what runs where, whether it is current and safe, how it is run, and
what it would take to change it. Nothing here derives a fact.
"""

from collections.abc import Callable, Mapping
from typing import Any

lazy from hq.domains.control_plane.observations.public_registry import ReleaseRecord, Vulnerability

from ..absence import NotRead
from ..answers.page import ResourceCollection
from ..integration_specs import DetailRead, ListRead, ResourceSpec, typed_keys
from ..projection import iso, page_of, projection_scope
from ..record_errors import one_of
from ..security import Capability
lazy from ..app_update_flow import UPDATE
lazy from ..app_updates import app_updates, managed_by
lazy from ..derived_reads import serialize_measurement
lazy from ..records.saves import row
lazy from ..upgrades import plans
lazy from .answers import (
    AdvisoryPart,
    AppUpdateRecord,
    AppUpdateRow,
    ContainerRecord,
    ContainerRow,
    ReleasePart,
    RepositoryPart,
    SupplyChainPart,
    UpgradeRecord,
    UpgradeRow,
    UsagePart,
)
lazy from .running import Container, containers


def _repository(repo: Any) -> RepositoryPart | None:
    """What the GitHub App says about the repository that builds this image:
    what production runs, where the default branch is, and what is open."""

    if repo is None:
        return None
    head = repo.head or {}
    return {
        "name": repo.name,
        "url": repo.url,
        "default_branch": repo.default_branch,
        "head": head.get("sha", ""),
        "deployed": repo.deployed_sha,
        "verified": bool(repo.verification_said),
        "open_pull_requests": [
            {
                "number": pull.number,
                "title": pull.title,
                "url": pull.url,
                "draft": pull.draft,
            }
            for pull in repo.pull_requests
        ],
    }


def _supply_chain(item: Container) -> SupplyChainPart:
    """What its publisher attached to the digest that runs, and what OSV knows
    against those packages, fixed versions included."""

    standing = item.standing
    provenance, attested, listed = standing.provenance, standing.attested, standing.listed
    return {
        "source": standing.upstream,
        "source_known_by": standing.source_from,
        "provenance": (
            {
                "format": provenance.format,
                "revision": provenance.revision,
                "builder": provenance.builder,
                "built_at": iso(standing.built_at),
                "built_on": list(standing.built_on),
                "commit_url": item.commit_url,
            }
            if provenance
            else None
        ),
        "packages": standing.packages,
        "sbom": listed.sbom if listed else "",
        "packages_of_base": listed.digest if listed and standing.base else "",
        "attestations_unread": attested.unread if attested else NotRead("its registry").words,
        "vulnerabilities_read_at": iso(standing.checked_at),
        "vulnerabilities": [
            {
                "id": finding.id,
                "package": finding.package,
                "installed": finding.installed,
                "severity": finding.severity,
                "summary": finding.summary,
                "url": finding.url,
                "fixed": list(finding.fixed),
            }
            for finding in standing.findings
        ],
        "urgent": [finding.id for finding in standing.urgent],
        "standard": serialize_measurement(item.supply_chain),
    }


def _usage(usage: Any) -> UsagePart | None:
    """What it uses beside its limits, when its sweep sampled it: bytes and
    how they were counted, CPU as a share of one core since the sweep before."""

    if usage is None:
        return None
    return {
        "memory_bytes": usage.memory,
        "memory_counted_as": usage.memory_basis,
        "memory_limit_bytes": usage.memory_limit or None,
        "memory_of_limit_percent": usage.memory_of_limit,
        "cpu_percent_of_one_core": usage.cpu_percent,
        "cpu_limit": usage.cpu_limit or None,
        "read_at": iso(usage.read_at),
    }


def serialize_container(item: Container) -> ContainerRecord:
    standing = item.standing
    return {
        "address": item.address,
        "machine": item.machine.name,
        "name": item.running.name,
        "compose_project": item.running.stack,
        "url": item.url,
        "state": item.running.state,
        "status": item.running.status,
        "observed_at": iso(item.running.observed_at),
        "serves": list(item.serves),
        "image": {
            "reference": item.running.image,
            "registry": standing.image.registry,
            "repository": standing.image.repository,
            "tag": standing.tag,
            "digest": standing.digest,
            "image_id": standing.image_id,
            "pinned": standing.pinned,
            "built": iso(standing.built),
            "source": standing.source,
        },
        "standing": {
            "state": standing.state,
            "summary": standing.summary,
            "newer": list(standing.newer),
            "latest": standing.latest,
            "release": _release(standing.release),
            "advisories": [
                {**_advisory(advisory), "vulnerabilities": [list(pair) for pair in advisory.vulnerabilities]}
                for advisory in standing.advisories
            ],
            "unmatched_advisories": standing.unmatched,
            "unread": standing.unread,
            "registry_read_at": iso(standing.read_at),
            "upstream_read_at": iso(standing.upstream_read_at),
        },
        "project": (
            {"name": item.project.name, "slug": item.project.slug, "url": item.project.get_absolute_url()}
            if item.project is not None
            else None
        ),
        "repository": _repository(standing.repository),
        "compose": (
            {"repository": managed.repository, "app": managed.app, "file": managed.file, "url": managed.url}
            if (managed := managed_by(item)) is not None
            else None
        ),
        "runtime": item.runtime.stored() | {"host": item.machine.name} if item.runtime is not None else None,
        "usage": _usage(item.usage),
        "hardening": serialize_measurement(item.hardening),
        "supply_chain": _supply_chain(item),
    }


def _listed(
    found: Callable[[], list[Any]], serialize: Callable[[Any], Mapping[str, Any]], limit: int
) -> ResourceCollection:
    with projection_scope():
        return page_of(found(), limit, each=serialize)


def _one[Record](found: Callable[[], list[Any]], address: str, serialize: Callable[[Any], Record]) -> Record:
    """The item addressed ``machine:container``: a container, or its plan."""

    with projection_scope():
        addressed = one_of(
            found(),
            lambda each: getattr(each, "container", each).address == address,
            "No container answers to that address.",
        )
        return serialize(addressed)


def list_containers(*, limit: int = 50) -> ResourceCollection:
    """Every running container, worst standing first, as the containers page lists them."""

    return _listed(containers, serialize_container, limit)


def get_container(address: str) -> ContainerRecord:
    return _one(containers, address, serialize_container)


def _release(release: ReleaseRecord | None) -> ReleasePart | None:
    if release is None:
        return None
    return {"tag": release.tag, "url": release.url, "published": iso(release.published_at)}


def _advisory(item: Vulnerability) -> AdvisoryPart:
    return {"id": item.id, "severity": item.severity, "summary": item.summary, "url": item.url}


def serialize_plan(plan: Any) -> UpgradeRecord:
    ends = {
        "from": {"tag": plan.container.standing.tag, "digest": plan.container.standing.digest},
        "to": {"tag": plan.target_tag, "digest": plan.target_digest},
    }
    return row(
        plan,
        UpgradeRecord,
        address=plan.container.address,
        release=_release(plan.release),
        fixes=map(_advisory, plan.fixes),
        introduces=map(_advisory, plan.introduces),
        data=[mount.stored() for mount in plan.data],
        **ends,
    )


def list_upgrades(*, limit: int = 50) -> ResourceCollection:
    """Every container something newer is published for, and what upgrading it would take."""

    return _listed(plans, serialize_plan, limit)


def get_upgrade(address: str) -> UpgradeRecord:
    return _one(plans, address, serialize_plan)


def _key(update: Any) -> str:
    return f"{update.repository.replace('/', ':')}:{update.number}:{update.app}"


def serialize_app_update(update: Any) -> AppUpdateRecord:
    return row(
        update,
        AppUpdateRecord,
        key=_key(update),
        containers=[item.address for item in update.containers],
        pins=[
            {
                "service": pin.service,
                "before": pin.before.tagged if pin.before else None,
                "after": pin.after.tagged,
                "digest": pin.digest,
                "scanned": pin.scanned,
            }
            for pin in update.pins
        ],
        fixes=map(_advisory, update.fixes),
        brings=map(_advisory, update.brings),
        sequence=f"{UPDATE.name}:{update.pull_request}",
    )


def list_app_updates(*, limit: int = 50) -> ResourceCollection:
    """Every open update of an app's Compose pins, and what it would move."""

    return _listed(lambda: list(app_updates()), serialize_app_update, limit)


def get_app_update(key: str) -> AppUpdateRecord:
    with projection_scope():
        return serialize_app_update(
            one_of(app_updates(), lambda update: _key(update) == key, "No open app update answers to that key.")
        )


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "containers",
            "Containers",
            "Every running container: its image and whether it is current and safe, its runtime, "
            "memory and CPU, and its hardening.",
            Capability.READ,
            listing=ListRead(list_containers, item=ContainerRecord, fields=typed_keys(ContainerRow)),
            detail=DetailRead(get_container, example="docker-host-01:jellyfin"),
            identifier="address",
            web_route="control_plane:containers",
        ),
        ResourceSpec(
            "upgrades",
            "Upgrades",
            "Every running container with a newer release: target digest, fixes, data, verification, "
            "blockers and steps. Read-only.",
            Capability.READ,
            listing=ListRead(list_upgrades, item=UpgradeRecord, fields=typed_keys(UpgradeRow)),
            detail=DetailRead(get_upgrade, example="docker-host-01:jellyfin"),
            identifier="address",
            web_route="control_plane:containers",
        ),
        ResourceSpec(
            "app_updates",
            "App updates",
            "Every open Renovate pull request that moves an app's Compose pins: each pin before and after, "
            "the containers it moves, its checks, and what it fixes and brings. Read-only.",
            Capability.READ,
            listing=ListRead(list_app_updates, item=AppUpdateRecord, fields=typed_keys(AppUpdateRow)),
            detail=DetailRead(get_app_update, example="example:homelab:58:home-automation"),
            identifier="key",
            web_route="control_plane:containers",
        ),
    )
