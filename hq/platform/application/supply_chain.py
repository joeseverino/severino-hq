"""The standard an image's supply chain is held to: whether what runs can be
traced, and whether anything known is wrong with it.

Measured from what HQ reads about the image rather than from the container
(docs/Derived-Facts.md#containers-and-images), all of it anonymously and none
of it touching the image itself, so a check HQ could not read says so rather
than failing. What only its publisher can attach (a package list, build
provenance) is a fact on its page, never a check its operator could fail.
"""

from datetime import UTC, datetime
from typing import Any, Final

from hq.domains.control_plane.observations.public_registry import (
    IMAGE_KIND,
    AdvisoryRecord,
    VulnerabilitiesRecord,
    VulnerabilityFinding,
)

from .checks import Check, Examples, Reading
from .containers.findings import UPDATE
from .containers.image_findings import Aim
from .findings.steps import Do
from .standards import Measurement, measure
from .ui import counted
lazy from .containers.running import example

IMAGE_UNREAD: Final = "Its image has not been read"


def _pulled(container: Any) -> bool:
    """Whether a registry holds what runs, so a pin, a source and a tag
    apply to it: an image built on its host has none."""

    return not container.standing.built_here


def _source_known(container: Any) -> Reading:
    standing = container.standing
    if standing.source:
        return Reading.met()
    return Reading.unavailable(IMAGE_UNREAD) if standing.read_at is None else Reading.unmet()


def _no_urgent(container: Any) -> Reading:
    """Unmet only when the release its update moves it to is clear of one: a
    serious vulnerability no update fixes is said, and failed once one does."""

    standing = container.standing
    if standing.checked is None:
        return Reading.unavailable("Its packages have not been checked for vulnerabilities")
    if standing.urgent:
        return Reading.unmet()
    if standing.unfixed and standing.fix_unread:
        return Reading.unavailable(note=f"The packages of {standing.latest} have not been checked")
    if standing.unfixed:
        count = counted(len(standing.unfixed), "serious vulnerability", "serious vulnerabilities")
        return Reading.met(f"{count}, {standing.unfixed_said}")
    return Reading.met()


def _no_advisory(container: Any) -> Reading:
    """Unmet only when its update's release is clear of an advisory against
    what runs: one no update fixes is said, and failed once one does."""

    standing = container.standing
    if not standing.source or standing.upstream_read_at is None:
        return Reading.unavailable("Its project's advisories have not been read")
    if any(item in standing.advisories for item in standing.fixable):
        return Reading.unmet()
    if standing.advisories:
        return Reading.met(f"{counted(len(standing.advisories), 'advisory', 'advisories')}, {standing.unfixed_said}")
    return Reading.met()


def _tag_current(container: Any) -> Reading:
    standing = container.standing
    if standing.read_at is None or not standing.tag:
        return Reading.unavailable(IMAGE_UNREAD)
    return Reading.judged(not standing.moved_to)


def _scan(*findings: VulnerabilityFinding) -> VulnerabilitiesRecord:
    """An example's packages checked against OSV, with what was found."""

    return VulnerabilitiesRecord(digest="sha256:aaa", findings=findings)


STANDARD: tuple[Check, ...] = (
    Check(
        "source-known",
        "Source repository known",
        _source_known,
        "Without it, no release or advisory can be matched to what runs.",
        Do("Name the repository it is built from in its settings in HQ.", label="Name source repository"),
        applies=_pulled,
        unmet="Source repository unknown",
        breaks=({"source": ""},),
    ),
    Check(
        "no-urgent",
        "No fixable serious vulnerability",
        _no_urgent,
        "It has a critical or high vulnerability that its update fixes.",
        Do("Apply its update.", label="Upgrade release"),
        serious=True,
        raised_by=UPDATE,
        unmet="Has a serious vulnerability its update fixes",
        breaks=(
            {
                "aimed": Aim("1.3.0", checked=_scan()),
                "checked": _scan(VulnerabilityFinding(id="GHSA-1", severity="high", fixed=("1.2.1",))),
            },
        ),
        # Only a serious one a release fixes is urgent.
        keeps=(
            {
                "checked": _scan(
                    VulnerabilityFinding(id="GHSA-2", severity="low", fixed=("1.2.1",)),
                    VulnerabilityFinding(id="GHSA-3", severity="critical", fixed=("1.2.1",)),
                )
            },
        ),
    ),
    Check(
        "no-advisory",
        "No fixable advisory",
        _no_advisory,
        "Its own project says this version is affected, and its update's release is not.",
        Do("Upgrade past the patched version.", label="Upgrade release"),
        serious=True,
        raised_by=UPDATE,
        unmet="An advisory its update fixes names its version",
        breaks=(
            {"aimed": Aim("1.1"), "advisories": (AdvisoryRecord(id="GHSA-4", vulnerabilities=(("< 1.1", "1.1"),)),)},
        ),
        # One nothing published fixes is said, never failed.
        keeps=({"advisories": (AdvisoryRecord(id="GHSA-5", vulnerabilities=(("<= 1.0", ""),)),)},),
    ),
    Check(
        "tag-current",
        "Tag still points at the running build",
        _tag_current,
        "The tag was rebuilt or moved since this was pulled, often for a fix.",
        Do("Pull it again, or pin the new digest.", label="Pull image"),
        applies=_pulled,
        unmet="The tag has moved since this build was pulled",
        breaks=({"moved_to": "sha256:bbb"},),
    ),
)


def supply_chain_of(container: Any) -> Measurement:
    return measure(container, STANDARD, reads=IMAGE_KIND)


_READ = datetime(2026, 1, 1, tzinfo=UTC)

# An image whose source, packages and advisories were all read and found sound.
EXAMPLES = Examples(
    checks=STANDARD,
    subject=lambda record: example(**record),
    kept={
        "source": "https://github.com/example/web",
        "read_at": _READ,
        "upstream_read_at": _READ,
        "checked": _scan(),
    },
)
