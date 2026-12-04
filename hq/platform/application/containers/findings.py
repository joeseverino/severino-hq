"""Findings about what each container runs, each with the help HQ derived.

One per image version on its machine for an advisory, a newer release or a bare
tag, and one per container for the hardening standard it fails
(``HARDENING_STANDARD``).
"""

import shlex
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from typing import Any

from django.utils.text import capfirst

from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.observations.public_registry import IMAGE_KIND
from hq.platform.application.routes import reverse

from ..display_words import Code
from ..entity_links import entity_link
from ..exposure import LEVELS, OPEN, UNKNOWN, exposure_of_container, status_at
from ..findings.model import (
    CANNOT_EDIT_COMPOSE,
    CONTAINERS_CARD,
    Fact,
    Finding,
    FindingEstate,
    FindingRule,
    LookInto,
    distinct,
    opens,
)
from ..findings.standard import Help, Measured, Per, Standard
from ..findings.steps import Advice, ByHand, Do, Why
from ..images import fixed_in
from ..projection import read_once
from ..references import Kind
from ..standards import Check
from ..tone import Tone
from ..ui import agreed, ended
from ..workflow_contracts import ActionLink
from .hardening import help_for
from .running import VULNERABLE, Container, ImageStanding, containers
from .standard import HARDENING, STANDARD
lazy from ..app_update_flow import UPDATE as WAY
lazy from ..app_updates import UpdateKind, UpdateState, has_update, plan_for, update_state
lazy from ..asks import Standing
lazy from ..cadence import ControllerSweepCommand
lazy from ..sequences import UNLESS_STALLED
lazy from ..topology_estate import machine_nodes
lazy from ..upgrades import HIGH, MAJOR, Plan

# The files a stack's override is read from, beside its compose file.
OVERRIDES = (
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)
# Why an update is a person's to apply: no repository holds the container's
# Compose files, so no pull request will move it.
BY_HAND = "No repository HQ reads holds its Compose files."
ADVISORY = "container-image-advisory"
UPDATE = "container-image-update"
UNPINNED = "container-image-unpinned"


def _images(rule: str) -> Callable[[FindingEstate], tuple[Finding, ...]]:
    """The detector of ``rule``: its findings among every image's."""

    def detect(_estate: FindingEstate) -> tuple[Finding, ...]:
        found = distinct(
            finding for finding in read_once("container_findings.images", _image_findings) if finding.rule == rule
        )
        return tuple(sorted(found, key=lambda finding: finding.said))

    return detect


def _image_findings() -> tuple[Finding, ...]:
    """Each image's findings, on the machine they run on."""

    machine = machine_nodes()
    images: dict[tuple[str, str], list[Container]] = {}
    for item in containers():
        if at := machine(item.machine.name):
            images.setdefault((at, item.standing.label), []).append(item)
    return tuple(finding for (at, _label), running in images.items() for finding in _of(running, at))


def _of(running: list[Container], subject: str) -> Iterator[Finding]:
    """What one image at one version asks of the machine that runs it, said
    once however many of its containers run it."""

    standing = running[0].standing
    lead = _lead(running)
    state = update_state(lead)
    plan = state.plan
    if has_update(lead, state):
        yield _update(running, subject, plan, state)
    elif standing.state == VULNERABLE and needs_you(standing, running):
        yield _advisory(running, subject, plan)
    if by_tag := [item for item in running if _unpinned(item.standing)]:
        yield _unpinned_finding(by_tag, subject)


def _update(running: list[Container], subject: str, plan: Plan | None, state: UpdateState) -> Finding:
    """The one move of an image, carrying what it fixes of what runs, and
    as urgent as that is where it is more than the move."""

    claim = "Has an update" + (f", {state.move}" if state.move else "")
    upgrade = _upgrade(running, plan, state)
    severity = Tone.ATTENTION
    standing = running[0].standing
    if standing.state == VULNERABLE:
        level, reached = _reach(running)
        severity = Tone.worst((severity, status_at(Tone.SERIOUS if standing.serious else Tone.ATTENTION, level)))
        # An open pull request's facts already say what it fixes.
        said = {label for label, _value in upgrade["evidence"]}
        upgrade["evidence"] = (
            *upgrade["evidence"],
            *((("Fixes", plan.fixes_said.short),) if plan is not None and "Fixes" not in said else ()),
            ("Worst severity", capfirst(standing.worst)),
            ("Exposure", reached),
        )
    # Once a press is asked, its card says where that stands, as its way
    # words it; while its run is under way, the run's own standing says it.
    lines = WAY.lines(state.flow)
    under_way = upgrade.pop("under_way", None) or (lines.under_way if lines is not None else None)
    asked = lines is not None and (state.flow.at_work or lines.failed)
    explanation = _way_said(state) if asked and not under_way else state.words
    # What the claim and its line say is not said again among its facts; a
    # link opens a page, which no words say.
    words = f"{claim} {explanation}".casefold()
    upgrade["evidence"] = tuple(
        fact for fact in upgrade["evidence"] if not isinstance(fact[1], str) or fact[1].casefold() not in words
    )
    # A merge not yet applied is looked into at the commit its host is asked to apply.
    merged = state.action.target["head_sha"] if state.kind == UpdateKind.MERGED and state.action else ""
    return _found(
        running,
        subject,
        rule=UPDATE,
        severity=severity,
        claim=claim,
        explanation=explanation,
        under_way=under_way,
        look_into=LookInto(revision=merged),
        **upgrade,
    )


def needs_you(standing: ImageStanding, running: list[Container]) -> bool:
    """Whether a version asks something of you: an upgrade its plan
    recommends, or, a vulnerable one with none, the internet may reach it.
    Otherwise its page says what is known and there is nothing to do yet."""

    plan = plan_for(_lead(running))
    if plan is not None and plan.recommended:
        return True
    return standing.state == VULNERABLE and any(
        exposure_of_container(item).level in (OPEN, UNKNOWN) for item in running
    )


def _names(running: list[Container]) -> str:
    return ", ".join(item.running.name for item in running)


def _lead(running: list[Container]) -> Container:
    """The container whose page plans the image's upgrade: the first HQ watches."""

    return next((item for item in running if item.running.watcher), running[0])


def _found(running: list[Container], subject: str, **said: Any) -> Finding:
    """A finding about one image on one machine: each container that runs it,
    what the card leads with and the steps it gives, and the containers page,
    which helps whatever the card leads with. It is about the container whose
    page plans the image's upgrade."""

    primary = said.pop("primary", None)
    containers = _containers()
    offers = (
        *said.pop("offers", ()),
        *(() if primary is not None and primary.url == containers.url else (containers,)),
    )
    return Finding(
        subject=subject,
        part=_lead(running).running.name,
        part_label=_names(running),
        evidence=(
            *(("Container", item.link) for item in running),
            ("Machine", entity_link("machine", running[0].machine.name)),
            *said.pop("evidence", ()),
        ),
        **_read(running),
        primary=primary,
        offers=offers,
        **said,
    )


def _containers() -> ActionLink:
    return opens("Open containers", reverse("control_plane:containers"))


def _read(running: list[Container], *, standing: bool = True) -> dict[str, Any]:
    """The oldest reading a finding about ``running`` is drawn from, and its
    kind: where each runs, and, for what its image stands at, the registry's."""

    found = [(item.running.observed_at, RUNTIME_KIND) for item in running]
    found.append((running[0].standing.read_at if standing else None, IMAGE_KIND))
    at, kind = min(((at, kind) for at, kind in found if at is not None), default=(None, ""))
    return {"observed_at": at, "reads": kind}


def _upgrade(running: list[Container], plan: Plan | None, state: UpdateState | None = None) -> dict[str, Any]:
    """What a card about moving ``running`` on does: the one action its
    update's state offers (``update_state``), else why it offers none; and
    the page that plans it with no step, for a move its plan says is not
    worth making (``Plan.recommended``)."""

    lead = _lead(running)
    # HQ plans only what it watches; the containers page stands in for any other.
    page = opens("Upgrade plan", f"{lead.url}#upgrade") if plan is not None and lead.running.watcher else _containers()
    state = state or update_state(lead)
    # An image built on its host offers whatever its repository's state does.
    if not lead.standing.built_here and not has_update(lead, state):
        return {"primary": page}
    evidence = (
        *(state.update.evidence if state.update else ()),
        *(_risk(plan) if plan else ()),
        *_way(state),
    )
    if state.kind == UpdateKind.BY_HAND and plan is not None:
        said = [*([MAJOR] if plan.change == MAJOR else []), *([f"fixes {len(plan.fixes)}"] if plan.fixes else [])]
        label = f"Upgrade to {plan.target_tag}" + (f" ({', '.join(said)})" if said else "")
        return {"primary": opens(label, page.url), "fixes": _by_hand(running, plan), "evidence": evidence}
    if state.flow.at_work:
        # Its own work's line says where it stands; the row opens its run.
        at = state.flow.at or state.flow.steps[-1]
        return {
            "primary": opens("Open its run", at.standing.url) if at.standing.url else None,
            **_said_once(UNLESS_STALLED, evidence),
        }
    if (in_way := state.approval.in_way) is not None and state.yours:
        # Another run holds it back: its line names that run and links to it.
        waits = Standing(word=in_way.waits, url=in_way.href)
        return {
            "under_way": waits,
            **_said_once(Do("Ask again once that run ends.", label=in_way.waits), evidence),
        }
    if state.offered is None:
        # What holds it back is what to clear, so it is the one step, said once.
        return _said_once(Do(state.approval.held or _way_said(state), label=_clears(state)), evidence)
    reads = ControllerSweepCommand(kinds=state.offered.reads) if state.offered.reads else None
    return {"evidence": evidence, "fixes": (state.offered.remedy,), "read_now": reads}


def _said_once(step: Do, evidence: tuple[Fact, ...]) -> dict[str, Any]:
    """``step`` as its one step and its reason, so the row says it once."""

    return {"fixes": (step,), "evidence": evidence, "no_help_reason": step.text}


def _clears(state: UpdateState) -> str:
    """The words on the control of what holds an update's press back."""

    if state.approval.adopt:
        return "Adopt its playbook"
    if state.approval.login:
        return "Authorize its run's login"
    if state.kind == UpdateKind.UNMATCHED:
        return "Match its Compose files"
    return "Clear what holds it back" if state.approval.held else "Open where it stands"


def _way(state: UpdateState) -> tuple[Fact, ...]:
    """Where what HQ was asked stands, as its way says it among a finding's facts."""

    lines = WAY.lines(state.flow)
    return (*lines.stopped, *lines.facts) if lines is not None else ()


def _way_said(state: UpdateState) -> str:
    """Where what HQ was asked stands, as its way says it in a sentence."""

    lines = WAY.lines(state.flow)
    return " ".join(part for part in (ended(lines.claim), lines.explanation) if part) if lines is not None else ""


def _held_back(standing: ImageStanding) -> str:
    """Why a vulnerable version has no upgrade to make, as the end of its title."""

    them = agreed(len(standing.known_vulnerabilities), "it", "them")
    return f", and {standing.held_back or f'no release fixes {them} yet'}"


def _risk(plan: Plan) -> tuple[tuple[str, str], ...]:
    """The upgrade's risk, where it is high enough to weigh before moving."""

    return (("Upgrade", plan.risk_said),) if plan.risk == HIGH else ()


def _advisory(running: list[Container], subject: str, plan: Plan | None) -> Finding:
    """What is known against a version no move offered fixes, said once
    however many advisories."""

    standing = running[0].standing
    fixed = fixed_in(
        patched for advisory in standing.advisories for _vulnerable, patched in advisory.get("vulnerabilities") or ()
    )
    _level, reached = _reach(running)
    upgrade = _upgrade(running, plan)
    upgrade["evidence"] = (
        *upgrade.get("evidence", ()),
        ("Worst severity", capfirst(standing.worst)),
        *((("Fixed in", fixed),) if fixed else ()),
    )
    return _found(
        running,
        subject,
        rule=ADVISORY,
        severity=Tone.ATTENTION,
        claim=f"{standing.label} has {standing.summary}{_held_back(standing)}",
        explanation=reached,
        **upgrade,
    )


def _unpinned(standing: ImageStanding) -> bool:
    """Started by tag alone from an image a registry was read to hold, so a
    digest names a build anyone can pull. An image the registry does not
    answer for, such as one built on its machine, has no pin to name."""

    return bool(not standing.pinned and standing.digest and standing.read_at and not standing.unread)


def _pin(item: Container) -> str:
    return f"{item.running.image}@{item.standing.digest}"


def _unpinned_finding(running: list[Container], subject: str) -> Finding:
    """A tag can later name a different build, so the next pull may run one
    nobody chose; a digest always names the same one."""

    pins = tuple(dict.fromkeys(_pin(item) for item in running))
    return _found(
        running,
        subject,
        rule=UNPINNED,
        severity=Tone.ATTENTION,
        claim=f"{running[0].running.image} runs by tag alone",
        explanation="A tag can later name a different build.",
        evidence=tuple(("Pin it as", Code(pin)) for pin in pins),
        fixes=_compose_steps(running, _pin),
        primary=_containers(),
    )


def _by_hand(running: list[Container], plan: Plan) -> tuple[Advice, ...]:
    """How the image is moved to the plan's target on its machine where no
    repository holds its Compose files: one step for each compose project that runs it."""

    standing = running[0].standing
    if standing.repository is not None:
        return (
            Do(
                f"{_names(running)} on {running[0].machine.name} is HQ's own image. Its release pipeline deploys it.",
                label="Deploy it through HQ's release",
            ),
        )
    wanted = replace(standing.image, tag=plan.target_tag, digest="").reference(plan.target_digest)
    return _compose_steps(running, lambda _item: wanted)


def _compose_steps(running: list[Container], image: Callable[[Container], str]) -> tuple[Advice, ...]:
    """For each compose project among ``running``, the image to set and the
    file that sets it, with the command that recreates its containers when HQ
    read the project. Without that, only what to set."""

    projects: dict[tuple[str, str], list[Container]] = {}
    for item in running:
        projects.setdefault((item.running.stack or item.running.name, image(item)), []).append(item)
    steps: list[Advice] = []
    for (_project, wanted), members in projects.items():
        machine, names = members[0].machine.name, _names(members)
        files = tuple(members[0].compose_files)
        services = [str((item.runtime or {}).get("service", "") or "") for item in members]
        start = (
            ByHand.on(
                machine,
                "Then start it again",
                "docker compose "
                + " ".join(f"-f {shlex.quote(path)}" for path in files)
                + " up -d "
                + " ".join(shlex.quote(service) for service in services),
                Why.NOT_GRANTED,
            )
            if files and all(services)
            else ()
        )
        if start:
            steps.append(
                Do(
                    ended(f"On {machine}, set the image of {names} in {_sets_image(files)}"),
                    value=f"image: {wanted}",
                    label="Set the image",
                )
            )
            steps.extend(start)
        else:
            steps.append(
                Do(
                    f"On {machine}, set the image of {names} where it is defined, then start it again.",
                    value=f"image: {wanted}",
                    label="Set the image",
                )
            )
    return tuple(steps)


def _sets_image(files: tuple[str, ...]) -> str:
    """The file whose image line decides: the project's override when it has
    one, since compose reads that last, else its compose file."""

    return next((path for path in files if path.rsplit("/", 1)[-1] in OVERRIDES), files[0])


def _on_machines(estate: FindingEstate) -> Iterator[Measured]:
    """Each container on a machine the estate holds, measured."""

    machines = {node.id for node in estate.nodes() if node.kind == "machine"}
    for item in containers():
        if (node := Kind.MACHINE.of(item.machine.name)) in machines:
            yield Measured(
                measurement=item.posture,
                name=item.running.name,
                node=node,
                part=item.running.name,
                reach=partial(_reached, item),
                **_read([item], standing=False),
            )


def _reached(item: Container, severity: Tone) -> tuple[Tone, str]:
    level, reached = _reach([item])
    return status_at(severity, level), reached


def _reach(running: list[Container]) -> tuple[str, str]:
    """What reaches the most exposed of ``running``, and the sentence that says so.

    What ranks a finding: the same problem is urgent where the internet
    reaches it and information where nothing routes to it.
    """

    exposure = min((exposure_of_container(item) for item in running), key=lambda found: LEVELS.index(found.level))
    return exposure.level, ended(exposure.sentence)


def _posture_help(check: Check, subjects: tuple[Measured, ...]) -> Help:
    helps = [help_for(about.measurement.subject, check) for about in subjects]
    return Help(fixes=tuple(fix for help in helps for fix in help.fixes))


# Only the checks it raises; the rest are notes on the container's page.
HARDENING_STANDARD = Standard(
    name=HARDENING,
    title="Container hardening",
    severity=Tone.SERIOUS,
    checks=tuple(check for check in STANDARD if check.raised_by == HARDENING),
    subjects=_on_machines,
    raises=Per.SUBJECT,
    operator_action=Do("Make the compose change on the container's page.", label="Make the compose change"),
    no_help_reason=CANNOT_EDIT_COMPOSE,
    bars={
        Tone.SERIOUS: "a container anyone may reach fails a serious hardening check",
        Tone.ATTENTION: "a container behind a login or on the tailnet fails a serious hardening check",
        Tone.NEUTRAL: "nothing routes to the container",
    },
    primary=_containers,
    helps=_posture_help,
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        ADVISORY,
        "Image advisories",
        Tone.ATTENTION,
        _images(ADVISORY),
        gathered=True,
        operator_action=Do("Move it to a release that fixes it.", label="Move to a release that fixes it"),
        no_help_reason=BY_HAND,
        card=CONTAINERS_CARD,
        bars={Tone.ATTENTION: "a container the internet may reach has an advisory no release fixes"},
    ),
    FindingRule(
        UPDATE,
        "Image updates",
        Tone.ATTENTION,
        _images(UPDATE),
        gathered=True,
        operator_action=Do("Move it to the newer release.", label="Move to the newer release"),
        no_help_reason=BY_HAND,
        card=CONTAINERS_CARD,
        bars={
            Tone.SERIOUS: "a container anyone may reach has a serious vulnerability the newer release fixes",
            Tone.ATTENTION: "a newer release of a container's image is out",
            Tone.NEUTRAL: "nothing routes to the container",
        },
    ),
    FindingRule(
        UNPINNED,
        "Image run by tag alone",
        Tone.ATTENTION,
        _images(UNPINNED),
        gathered=True,
        operator_action=Do("Pin it by digest in its compose file, then recreate it.", label="Pin it by digest"),
        no_help_reason=CANNOT_EDIT_COMPOSE,
        card=CONTAINERS_CARD,
        bars={Tone.ATTENTION: "an image a registry holds is run by its tag, with no digest"},
    ),
    HARDENING_STANDARD.rule(card=CONTAINERS_CARD),
)
