"""Whether a running container can be upgraded, and exactly how it would be.

A plan changes nothing; what it holds is docs/Derived-Facts.md's to list. The
same plan is on the container's page and in the ``upgrades`` resource, so a
person and an agent read one answer, each blocker an id an agent can act on.
HQ's own image is never upgraded from here: only its signed pipeline deploys it.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from django.utils.text import get_text_list

from .card_items import Answer
from .containers.image_findings import SERIOUS, ranked
from .containers.running import BEHIND, VULNERABLE, Container, containers, published_digest, standing_of
from .containers.words import named
from .describe import Describe
from .display_words import Code
from .images import affected, version
from .labels import capfirst
from .tone import Phrase, Tone
from .ui import counted, ended
lazy from . import exposure
lazy from .app_updates import plan_for
lazy from .containers.standard import DOCKER_SOCKETS, runtime_path, system_path
lazy from .exposure import LEVELS

PATCH = "patch"
MINOR = "minor"
MAJOR = "major"
UNKNOWN_CHANGE = "unknown"
LOW = "low"
MEDIUM = "medium"
HIGH = "high"


@dataclass(frozen=True, slots=True)
class Blocker:
    id: Annotated[str, Describe("What stands in the way, as a stable id an agent can act on, such as `mounts-unread`.")]
    reason: Annotated[str, Describe("What stands in the way, in a sentence.")]


@dataclass(frozen=True, slots=True)
class Plan:
    container: Container
    target_tag: str
    target_digest: str
    change: str
    release: Mapping[str, Any] | None
    # Of what makes the running version vulnerable, what the target is clear
    # of, and what known vulnerability the target would bring of its own.
    fixes: tuple[Mapping[str, Any], ...]
    introduces: tuple[Mapping[str, Any], ...]
    # Writable mounts holding the data it keeps.
    data: tuple[Mapping[str, Any], ...]
    verified_by: tuple[str, ...]
    blockers: tuple[Blocker, ...]
    # Why it would not apply on its own, though it may by a person's approval.
    not_automatic: tuple[Blocker, ...]

    @property
    def viable(self) -> bool:
        return not self.blockers

    @property
    def waits_on(self) -> tuple[Blocker, ...]:
        """Why it would not apply without a person, less what the page's own
        facts already say: the size of the move, what checks it afterwards and
        its exact build."""

        said = {"not-a-patch", "unverifiable", "no-target-digest"}
        return tuple(blocker for blocker in self.not_automatic if blocker.id not in said)

    @property
    def recommended(self) -> bool:
        return self.container.standing.recommended

    @property
    def stateful(self) -> bool:
        return bool(self.data)

    @property
    def fixes_said(self) -> Answer:
        """Of what is known against what runs, what the move fixes. Asked only
        where something is known: otherwise the band's vulnerabilities say it."""

        if self.fixes:
            return fixes_said(self.fixes)
        return Answer(f"None of {len(self.container.standing.known_vulnerabilities)}")

    @property
    def data_said(self) -> Answer:
        """The data it keeps, each mount named, in attention: a new version may rewrite it."""

        if not self.data:
            return Answer("Keeps no data", ("It has no writable mount",))
        sources = tuple(Code(str(mount.get("source", ""))) for mount in self.data)
        return Answer(
            Phrase(counted(len(self.data), "mount"), Tone.ATTENTION), ("A new version may rewrite it", *sources)
        )

    @property
    def verified_said(self) -> Answer:
        """What would show the new version works: the first over the rest, or nothing, in attention."""

        if not self.verified_by:
            return Answer(Phrase("Nothing", Tone.ATTENTION), ("HQ can only see that it stays running",))
        return Answer(capfirst(self.verified_by[0]), tuple(capfirst(what) for what in self.verified_by[1:]))

    @property
    def risk(self) -> str:
        if self.change == MAJOR or (self.stateful and not self.verified_by) or self.introduces:
            return HIGH
        if self.change == PATCH and self.verified_by and not self.stateful:
            return LOW
        return MEDIUM

    @property
    def change_label(self) -> str:
        """The size of the move, as a page says it: "Patch update"."""

        return f"{capfirst(self.change)} update" if self.change != UNKNOWN_CHANGE else "Update"

    @property
    def upgrade_said(self) -> str:
        """The move as the step that makes it says it: "Upgrade to 2.0.0 (major, fixes 1)"."""

        said = [*([MAJOR] if self.change == MAJOR else []), *([f"fixes {len(self.fixes)}"] if self.fixes else [])]
        return f"Upgrade to {self.target_tag}" + (f" ({', '.join(said)})" if said else "")

    @property
    def risk_reason(self) -> str:
        """Why upgrading carries the risk it does, or "" when the risk is low.

        The risk is of the upgrade going wrong, never the severity of what it
        fixes."""

        reasons = []
        if self.change in (MAJOR, MINOR):
            reasons.append(f"a {self.change} version")
        if self.introduces:
            reasons.append("a vulnerable new version")
        if self.stateful:
            reasons.append("stored data")
        if not self.verified_by:
            reasons.append("no check afterwards")
        return "" if self.risk == LOW else get_text_list(reasons, "and")

    @property
    def risk_said(self) -> str:
        """The risk as a sentence, as every page and card says it."""

        reason = self.risk_reason
        return ended(f"{capfirst(self.risk)} risk: {reason}" if reason else f"{capfirst(self.risk)} risk")


def change_between(running: str, target: str) -> str:
    """The size of the move, by the first number that differs."""

    old, new = version(running), version(target)
    if not old or not new:
        return UNKNOWN_CHANGE
    width = max(len(old), len(new))
    old, new = old + (0,) * (width - len(old)), new + (0,) * (width - len(new))
    for index, (was, becomes) in enumerate(zip(old, new, strict=True)):
        if was != becomes:
            return (MAJOR, MINOR)[index] if index < 2 else PATCH
    return UNKNOWN_CHANGE


def data_of(mounts) -> tuple[Mapping[str, Any], ...]:
    """The writable mounts that hold what the container keeps."""

    return tuple(
        mount
        for mount in mounts or ()
        if not mount.get("read_only")
        and mount.get("type") in ("volume", "bind")
        and mount.get("source") not in DOCKER_SOCKETS
        # A socket is a way to talk to something, not something kept.
        and not str(mount.get("source", "")).endswith(".sock")
        and not (mount.get("type") == "bind" and system_path(str(mount.get("source", ""))))
        # A runtime directory is emptied by every boot: a doorbell or a lock
        # file there is state for this run, never data to keep.
        and not (mount.get("type") == "bind" and runtime_path(str(mount.get("source", ""))))
    )


@dataclass(frozen=True, slots=True)
class _Aim:
    """What is known of the version a move goes to."""

    tag: str
    digest: str
    release: Mapping[str, Any] | None
    advisories: tuple[Mapping[str, Any], ...]
    checked: Mapping[str, Any] | None
    attested: Mapping[str, Any] | None


def _aim(standing: Any, reference: str) -> _Aim | None:
    """The version ``reference`` names, else the newest release published;
    None where it is what runs or nothing newer is."""

    if not reference:
        if standing.state not in (BEHIND, VULNERABLE) or not standing.newer:
            return None
        return _Aim(
            standing.latest,
            standing.target_digest,
            standing.release,
            standing.target_advisories,
            standing.target_checked,
            standing.target_attested,
        )
    aim = standing_of(reference)
    if not aim.tag or aim.tag == standing.tag:
        return None
    release = standing.release if aim.tag == standing.latest else None
    return _Aim(aim.tag, published_digest(aim.image), release, aim.advisories, aim.checked, aim.attested)


def plan_to(item: Container, reference: str = "") -> Plan | None:
    """The plan for moving one container to the image ``reference`` names,
    else to the newest release published; None where there is no move. Its
    one caller is the move an update offers (``app_updates.plan_for``)."""

    aim = _aim(item.standing, reference)
    if aim is None:
        return None
    standing = item.standing
    fixes, introduces = weigh(standing, aim.tag, aim.advisories, aim.checked)
    data = data_of(item.mounts)
    verified_by = _verified_by(item)
    change = change_between(standing.tag, aim.tag)
    blockers = _blockers(item, aim, introduces)
    return Plan(
        container=item,
        target_tag=aim.tag,
        target_digest=aim.digest,
        change=change,
        release=aim.release,
        fixes=fixes,
        introduces=introduces,
        data=data,
        verified_by=verified_by,
        blockers=blockers,
        not_automatic=_not_automatic(change, verified_by, blockers, _unvetted(aim)),
    )


def _found(checked: Mapping[str, Any] | None) -> dict[tuple[str, str], Mapping[str, Any]]:
    return {(str(item.get("id")), str(item.get("package"))): item for item in (checked or {}).get("findings") or ()}


def weigh(
    standing: Any, target: str, advisories, checked: Mapping[str, Any] | None
) -> tuple[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...]]:
    """What moving what runs (``standing``) to the version ``target`` fixes,
    and what it brings of its own: ``advisories`` are those against the target
    and ``checked`` its packages checked against OSV, None where not scanned.
    The one judge of a move, whether HQ found the release or a pull request pins it."""

    running = {str(advisory.get("id", "")) for advisory in standing.advisories}
    introduces = ranked(
        (*(advisory for advisory in advisories if advisory.get("id") not in running), *_brought(standing, checked))
    )
    return _fixed(standing, target, checked), introduces


def _fixed(standing: Any, target: str, checked: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], ...]:
    """Which of what makes the running version vulnerable the target is clear
    of: an advisory its range leaves the target out of, a serious package
    finding the target's checked packages no longer hold."""

    pairs = {str(item.get("id", "")): item.get("vulnerabilities") for item in standing.advisories}
    serious = {str(item.get("id", "")) for item in standing.serious_findings}
    after = None if checked is None else {str(item.get("id", "")) for item in (checked.get("findings") or ())}

    def clear(item: Mapping[str, Any]) -> bool:
        key = str(item.get("id", ""))
        if key in pairs and affected(target, [tuple(pair) for pair in pairs[key] or ()]) is False:
            return True
        return after is not None and key in serious and key not in after

    return ranked(item for item in standing.known_vulnerabilities if clear(item))


def _brought(standing: Any, checked: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], ...]:
    """Serious vulnerabilities in the target that what runs does not have."""

    if standing.checked is None or checked is None:
        return ()
    before = _found(standing.checked)
    return ranked(
        item for key, item in _found(checked).items() if key not in before and item.get("severity") in SERIOUS
    )


def _unvetted(aim: _Aim) -> tuple[Blocker, ...]:
    """What is not yet known about the target: its build, and its packages."""

    attested = aim.attested
    if attested is None or attested.get("unread"):
        return (Blocker("target-unread", "The new version's package list and build record have not been read yet."),)
    found = []
    if not attested.get("provenance"):
        found.append(
            Blocker("no-provenance", "The new version has no build provenance, so what it was built from is unknown.")
        )
    if not attested.get("packages"):
        found.append(
            Blocker(
                "no-package-list", "The new version has no package list, so it cannot be checked for vulnerabilities."
            )
        )
    elif aim.checked is None:
        found.append(Blocker("not-scanned", "The new version's packages have not been checked yet."))
    return tuple(found)


def _verified_by(item: Container) -> tuple[str, ...]:
    """What would say a new version works: its own health check, as its
    inspect or its status reports one, and a request to each name it serves."""

    checked = bool((item.runtime or {}).get("healthcheck")) or bool(item.running.check)
    return tuple(
        what
        for what, present in (
            ("its health check", checked),
            *((f"a request to {hostname}", True) for hostname in item.serves),
        )
        if present
    )


def _blockers(item: Container, aim: _Aim, introduces) -> tuple[Blocker, ...]:
    found = []
    if item.standing.repository is not None:
        found.append(Blocker("own-pipeline", "HQ's own image is deployed by its release pipeline."))
    if not aim.digest:
        found.append(Blocker("no-target-digest", f"The exact build of {aim.tag} has not been read yet."))
    if not item.running.watcher:
        found.append(Blocker("not-declared", "HQ does not track this container. Adopt it first."))
    if item.mounts is None:
        found.append(Blocker("mounts-unread", "Its mounts have not been read, so the data it keeps is unknown."))
    if introduces:
        found.append(Blocker("target-affected", f"{aim.tag} brings a known vulnerability of its own."))
    return tuple(found)


def _not_automatic(change: str, verified_by, blockers, unvetted=()) -> tuple[Blocker, ...]:
    """What keeps it from applying without a person: every blocker, what is
    not known about the target, and then the bar only a vetted patch clears."""

    found = [*blockers, *unvetted]
    if change != PATCH:
        found.append(Blocker("not-a-patch", f"A {change} update waits for you."))
    if not verified_by:
        found.append(
            Blocker("unverifiable", "Nothing would show that the new version works, other than that it stays running.")
        )
    return tuple(found)


def fixes_said(fixes: tuple[Mapping[str, Any], ...]) -> Answer:
    """What a move fixes, counted, over the first two it names."""

    return Answer(Phrase(counted(len(fixes), "known vulnerability", "known vulnerabilities"), Tone.GOOD), named(fixes))


def plans() -> list[Plan]:
    """Every container something newer is published for: fixes first, then by
    exposure, then least risky."""

    order = (LOW, MEDIUM, HIGH)
    found = [plan for plan in (plan_for(item) for item in containers()) if plan is not None]
    # What it fixes first, then the most exposed: an advisory the internet can
    # reach outranks the same one on the tailnet (``application.exposure``).
    return sorted(
        found,
        key=lambda plan: (
            not plan.fixes,
            LEVELS.index(exposure.exposure_of_container(plan.container).level),
            order.index(plan.risk),
            plan.container.address,
        ),
    )
