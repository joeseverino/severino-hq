"""Matching an image's packages against OSV, the open vulnerability database.

OSV answers for every ecosystem an SBOM names (Go, npm, PyPI, Maven, crates,
Alpine, Debian) with one keyless API, so an image's package list is checked in
one request per thousand packages, and each vulnerability's detail once. The
packages come from the SBOM its publisher attached (``application.attestations``);
nothing here touches the image.
"""

import json
import re
from collections.abc import Iterable, Mapping
from itertools import batched
from typing import Any
from urllib.parse import parse_qs, quote, unquote

lazy from cvss import CVSS3, CVSS4, CVSSError

from hq.platform.core.errors import UpstreamUnavailable
lazy from hq.domains.control_plane.observations.public_registry import VulnerabilityFinding

from .outside_service import OutsideService

API = "https://api.osv.dev/v1"
TIMEOUT_SECONDS = 20
# OSV's own limit on one batch.
BATCH = 1000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


# golang.org/x/mod/module's pseudoVersionRE.
_PSEUDO = re.compile(
    r"^v[0-9]+\.(0\.0-|\d+\.\d+-([^+]*\.)?0\.)\d{14}-[A-Za-z0-9]+(\+[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$"
)

# The ecosystem OSV's schema names for each package URL type it matches by URL.
_ECOSYSTEMS = {
    "golang": "Go",
    "npm": "npm",
    "pypi": "PyPI",
    "maven": "Maven",
    "cargo": "crates.io",
    "gem": "RubyGems",
    "nuget": "NuGet",
    "composer": "Packagist",
    "hex": "Hex",
    "pub": "Pub",
}


class OSVReadError(UpstreamUnavailable):
    """OSV could not be read, in words a person can act on."""


OSV = OutsideService("OSV", OSVReadError)


def _parsed(purl: str) -> tuple[str, str, str, str, dict[str, str]] | None:
    """``(type, namespace, name, version, qualifiers)`` of a package URL."""

    body, _, query = str(purl).removeprefix("pkg:").partition("?")
    body = body.partition("#")[0]
    path, _, version = body.rpartition("@")
    if not path or not version:
        return None
    kind, _, rest = path.partition("/")
    namespace, _, name = rest.rpartition("/")
    qualifiers = {key: values[0] for key, values in parse_qs(query).items() if values}
    # Trivy names a distribution package's epoch in a qualifier, Syft in the
    # version, where an advisory's versions have it.
    epoch = qualifiers.get("epoch")
    version = f"{epoch}:{unquote(version)}" if epoch else unquote(version)
    return kind.lower(), unquote(namespace), unquote(name), version, qualifiers


def _of_release(ecosystem: str, name: str, version: str, qualifiers: Mapping[str, str]) -> dict[str, Any]:
    """The query for a distribution's package: by the source package it was
    built from, at that package's own version where the two differ, as the
    ``upstream`` qualifier (``util-linux@2.38.1-5``) names both."""

    built_from, _, built_at = qualifiers.get("upstream", "").partition("@")
    return {"package": {"ecosystem": ecosystem, "name": built_from or name}, "version": built_at or version}


def _distro(qualifiers: Mapping[str, str], prefix: str) -> str:
    """The release a distribution qualifier names: ``3.21`` from ``os_version``
    or ``distro=alpine-3.21``."""

    if qualifiers.get("os_version"):
        return qualifiers["os_version"]
    return qualifiers.get("distro", "").removeprefix(f"{prefix}-")


def query_of(purl: str) -> dict[str, Any] | None:
    """The OSV query for one package, or None for an ecosystem OSV cannot match.

    OSV keys distribution packages by release (``Alpine:v3.21``, ``Debian:12``)
    and source package; everything else it matches by the package URL itself,
    without qualifiers.
    """

    parsed = _parsed(purl)
    if parsed is None:
        return None
    kind, namespace, name, version, qualifiers = parsed
    if kind == "apk" and namespace == "alpine":
        release = ".".join(_distro(qualifiers, "alpine").split(".")[:2])
        return _of_release(f"Alpine:v{release}", name, version, qualifiers) if release else None
    if kind == "deb" and namespace == "debian":
        release = _distro(qualifiers, "debian").split(".")[0]
        return _of_release(f"Debian:{release}", name, version, qualifiers) if release else None
    if kind in ("apk", "deb", "rpm", "generic", "docker", "oci"):
        return None
    head = f"pkg:{kind}/{quote(namespace, safe='/')}/{quote(name)}" if namespace else f"pkg:{kind}/{quote(name)}"
    return {"package": {"purl": f"{head}@{quote(version, safe='')}"}}


def _post(path: str, payload: Mapping[str, Any]) -> Any:
    return _read("POST", path, json.dumps(payload).encode())


def _get(path: str) -> Any:
    return _read("GET", path)


def _read(method: str, path: str, content: bytes | None = None) -> Any:
    """OSV's answer at ``path``. A redirect is not followed: OSV answers where
    it is asked, and a query moved by a 302 would arrive as a GET without its
    body."""

    headers = {} if content is None else {"Content-Type": "application/json"}
    url = f"{API}{path}"
    answer = OSV.ask(
        url, method=method, headers=headers, timeout=TIMEOUT_SECONDS, limit=MAX_RESPONSE_BYTES, content=content
    )
    if not answer.response.is_success:
        raise OSVReadError(f"OSV returned HTTP {answer.response.status_code}.", retry_at=answer.retry_at)
    return answer.json()


def _unordered(purl: str) -> bool:
    """Whether a package's version holds no place among its releases: a Go
    pseudo-version (``module.IsPseudoVersion`` in golang.org/x/mod), or the
    ``(devel)`` of a build with none."""

    parsed = _parsed(purl)
    return parsed is not None and parsed[0] == "golang" and bool(_PSEUDO.match(parsed[3]) or parsed[3] == "(devel)")


def matches(purls: Iterable[str], main: Iterable[str] = ()) -> tuple[int, dict[str, list[tuple[str, str]]]]:
    """``(packages checked, {purl: [(vulnerability id, modified)]})``.

    A main module (``attestations.main_modules``) with a pseudo-version is not
    asked. OSV orders Go versions by SemVer, where ``v0.0.0-<time>-<commit>``
    precedes every release, so a binary built from a checkout no tag names
    would match each advisory its project ever fixed. Grype refuses the same
    comparison by default (``allow-main-module-pseudo-version-comparison``).
    Its project's own advisories are matched against the image's release
    instead (``containers._advisories``).
    """

    unordered = {purl for purl in main if _unordered(purl)}
    asked = [(purl, query) for purl in purls if purl not in unordered and (query := query_of(purl)) is not None]
    found: dict[str, list[tuple[str, str]]] = {}
    for chunk in batched(asked, BATCH, strict=False):
        answer = _post("/querybatch", {"queries": [query for _purl, query in chunk]})
        for (purl, _query), result in zip(chunk, answer.get("results") or (), strict=False):
            ids = [
                (str(item.get("id", "")), str(item.get("modified", "")))
                for item in (result or {}).get("vulns") or ()
                if item.get("id")
            ]
            if ids:
                found[purl] = ids
    return len(asked), found


def detail(vulnerability_id: str) -> dict[str, Any]:
    return _get(f"/vulns/{quote(vulnerability_id, safe='')}")


def _package(purl: str) -> tuple[str, str] | None:
    """``(ecosystem, name)`` as OSV's schema names the package a package URL
    does: a Go module path, an npm name with its scope, a Maven
    ``groupId:artifactId``, a PEP 503 normalized PyPI name, a distribution's
    source package under its release."""

    query = query_of(purl)
    parsed = _parsed(purl)
    if query is None or parsed is None:
        return None
    if "ecosystem" in query["package"]:
        return query["package"]["ecosystem"], query["package"]["name"]
    kind, namespace, name, _version, _qualifiers = parsed
    ecosystem = _ECOSYSTEMS.get(kind)
    if ecosystem is None:
        return None
    if kind == "maven":
        return ecosystem, f"{namespace}:{name}"
    if kind == "pypi":
        return ecosystem, re.sub(r"[-_.]+", "-", name).lower()
    return ecosystem, f"{namespace}/{name}" if namespace else name


def _names(entry: Mapping[str, Any], wanted: tuple[str, str]) -> bool:
    """Whether an affected entry is about the package ``wanted`` names."""

    package = entry.get("package") or {}
    name = str(package.get("name", ""))
    if wanted[0] == "PyPI":
        name = re.sub(r"[-_.]+", "-", name).lower()
    return (str(package.get("ecosystem", "")), name) == wanted


# The urgencies Debian's security team gives a vulnerability in its package.
# "Unimportant" is one it judges no risk as Debian ships it; "not yet
# assigned" and "end-of-life" judge nothing.
_URGENCIES = frozenset({"high", "medium", "low", "unimportant"})


def severity(vulnerability: Mapping[str, Any], affected: Iterable[Mapping[str, Any]]) -> str:
    """How bad one vulnerability is for the package ``affected`` is about, ""
    where nobody says.

    The distribution's word leads, since it judges the package as it builds
    and ships it; then the word the database gives; then the worst of the
    CVSS vectors, which judge the project's code wherever it runs.
    """

    stated = [entry.get("ecosystem_specific") or {} for entry in affected]
    urgency = next((word for each in stated if (word := str(each.get("urgency"))) in _URGENCIES), "")
    database = str((vulnerability.get("database_specific") or {}).get("severity") or "")
    named = urgency or database or next((str(each["severity"]) for each in stated if each.get("severity")), "")
    if named:
        return named.lower()
    vectors = (*(vulnerability.get("severity") or ()), *(each for at in affected for each in at.get("severity") or ()))
    scored = [score for each in vectors if (score := _scored(str(each.get("type")), str(each.get("score"))))]
    return max(scored)[1] if scored else ""


def _scored(kind: str, vector: str) -> tuple[Any, str] | None:
    """The base score of a CVSS 3 or 4 vector, and its severity in words."""

    try:
        if kind == "CVSS_V4":
            four = CVSS4(vector)
            return four.base_score, four.severity.lower()
        if kind == "CVSS_V3":
            three = CVSS3(vector)
            return three.base_score, three.severities()[0].lower()
    except CVSSError:
        return None
    return None


def finding(vulnerability: Mapping[str, Any], purl: str, modified: str = "") -> dict[str, Any]:
    """One vulnerability as it bears on one package: what fixes it, how bad,
    read from the affected entries about that package alone."""

    parsed = _parsed(purl)
    kind, _namespace, name, installed, _qualifiers = parsed or ("", "", purl, "", {})
    _namespace = unquote(_namespace)
    wanted = _package(purl)
    about = [each for each in vulnerability.get("affected") or () if wanted is not None and _names(each, wanted)]
    fixed = (
        str(event["fixed"])
        for entry in about
        for bounds in entry.get("ranges") or ()
        for event in bounds.get("events") or ()
        if event.get("fixed")
    )
    identifier = str(vulnerability.get("id", ""))
    return {
        "id": identifier,
        "package": f"{_namespace}/{name}" if _namespace and kind not in ("apk", "deb") else name,
        "installed": installed,
        "fixed": tuple(dict.fromkeys(fixed)),
        "severity": severity(vulnerability, about),
        "summary": str(vulnerability.get("summary") or "")[:300],
        # A distribution's record names the vulnerabilities it is about as its upstream.
        "aliases": tuple(
            str(alias) for alias in (*(vulnerability.get("aliases") or ()), *(vulnerability.get("upstream") or ()))
        )[:8],
        "url": f"https://osv.dev/vulnerability/{quote(identifier, safe='')}",
        "modified": modified or str(vulnerability.get("modified", "")),
    }


def grouped(findings: Iterable[VulnerabilityFinding]) -> tuple[VulnerabilityFinding, ...]:
    """Each vulnerability once per package, in the order first found.

    OSV's aliases name the same vulnerability in other databases, symmetric
    and transitive by its schema, so a GHSA record and the GO record of one
    vulnerability are one finding: under the id of the one that rates it,
    with every fixed version either names. A Debian advisory (``DSA-``)
    names every vulnerability one upload fixes, unrated, so it is left out
    where the record of any of them is here to say it.
    """

    # (where, names, members), each the package and version it is found in.
    groups: list[tuple[tuple[str, str], set[str], list[VulnerabilityFinding]]] = []
    found = tuple(findings)
    told = {((item.package, item.installed), alias) for item in found if not _bundle(item) for alias in item.aliases}
    for item in found:
        where = (item.package, item.installed)
        if _bundle(item) and any((where, alias) in told for alias in item.aliases):
            continue
        names = {item.id, *item.aliases} - {""}
        joined = [group for group in groups if group[0] == where and group[1] & names]
        members = [member for group in joined for member in group[2]]
        if joined:
            at = groups.index(joined[0])
            groups[at] = (where, names.union(*(group[1] for group in joined)), [*members, item])
            for group in joined[1:]:
                groups.remove(group)
        else:
            groups.append((where, names, [item]))
    return tuple(_merged(names, members) for _where, names, members in groups)


def _bundle(item: VulnerabilityFinding) -> bool:
    return item.id.startswith(("DSA-", "DLA-"))


def _merged(names: set[str], members: list[VulnerabilityFinding]) -> VulnerabilityFinding:
    lead = min(members, key=lambda member: (not member.severity, member.id))
    return lead.model_copy(
        update={
            "aliases": tuple(sorted(names - {lead.id})),
            "fixed": tuple(dict.fromkeys(fixed for member in members for fixed in member.fixed)),
        }
    )
