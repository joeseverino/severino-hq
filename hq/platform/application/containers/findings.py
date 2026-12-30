"""Findings about what each container runs, each with the help HQ derived.

One per image version on its machine for an advisory, a newer release or a bare
tag, and one per container for the hardening standard it fails
(``HARDENING_STANDARD``).
"""

import shlex
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from typing import Any

from hq.domains.control_plane.observations.portainer import RUNTIME_KIND
from hq.domains.control_plane.observations.public_registry import IMAGE_KIND
from hq.platform.application.routes import reverse

from ..checks import Check
from ..display_words import Code
from ..entity_links import entity_link
from ..exposure import LEVELS, OPEN, UNKNOWN, Level as Exposed, exposure_of_container, status_at
from ..findings.model import (
    CONTAINERS_CARD,
    Fact,
    Finding,
    FindingEstate,
    FindingRule,
    Level,
    LookInto,
    distinct,
    level_at,
    opens,
    opens_its_kind,
)
from ..findings.standard import Help, Measured, Per, Standard
from ..findings.steps import Advice, ByHand, Do, Why, Yours
from ..images import fixed_in
from ..labels import capfirst, dotted, prose, short_commit
from ..projection import projected
from ..quoted import Quoted
from ..references import Kind
from ..tone import Tone
from ..ui import agreed, ended
from ..workflow_contracts import ActionLink
from .hardening import help_for
from .running import VULNERABLE, Container, ImageStanding, containers
from .standard import HARDENING, STANDARD
lazy from ..app_update_approval import beside_said, releasing, releasing_now
lazy from ..app_update_flow import UPDATE as UPDATE_FLOW, moves_of
lazy from ..app_update_open import OPEN as OPENS_PULL
lazy from ..app_updates import UpdateKind, UpdateState, has_update, managed_by, update_state
lazy from ..instances import instances
lazy from ..sequence_steps import UNLESS_STALLED
lazy from ..topology_estate import machine_node
lazy from ..upgrades import HIGH, Plan

# The files a stack's override is read from, beside its compose file.
OVERRIDES = (
    "compose.override.yaml",
    "compose.override.yml",
    "docker-compose.override.yaml",
    "docker-compose.override.yml",
)
# Why an update is a person's to apply: no repository holds the container's
# Compose files, so no pull request will move it.
BY_HAND = "No connected repository has its Compose files."
ADVISORY = "container-image-advisory"
UPDATE = "container-image-update"
UNPINNED = "container-image-unpinned"


def _images(rule: str) -> Callable[[FindingEstate], tuple[Finding, ...]]:
    """The detector of ``rule``: its findings among every image's."""

    def detect(_estate: FindingEstate) -> tuple[Finding, ...]:
        found = distinct(finding for of, finding in _image_findings() if of == rule)
        return tuple(sorted(found, key=lambda finding: finding.said))

    return detect


@projected
def _image_findings() -> tuple[tuple[str, Finding], ...]:
    """Each image's findings, each with the rule it is of, on the machine they run on."""

    images: dict[tuple[str, str], list[Container]] = {}
    for item in containers():
        if at := machine_node(item.machine.name):
            images.setdefault((at, item.standing.label), []).append(item)
    moved = ((machine_node(items[0].machine.name), items) for items in _moved_together().values())
    return (
        *(found for at, items in moved if at for found in _offered(items, at)),
        *(found for (at, _label), running in images.items() for found in _of(running, at)),
    )


def _of(running: list[Container], subject: str) -> Iterator[tuple[str, Finding]]:
    """What one image at one version asks of the machine that runs it, said
    once however many of its containers run it."""

    standing = running[0].standing
    lead = _lead(running)
    state = update_state(lead)
    plan = state.plan if state is not None else None
    # An update of its settings alone leaves the image, so it answers no advisory,
    # and one no repository holds is a fact its page says: only what is known
    # against what runs is raised.
    if state is not None and has_update(lead) and not state.settings and state.kind != UpdateKind.BY_HAND:
        if not state.workflow:
            yield from _offered(running, subject)
    elif standing.state == VULNERABLE and asks_you(running):
        yield ADVISORY, _advisory(running, subject, plan)
    if by_tag := [item for item in running if _unpinned(item.standing) and managed_by(item) is not None]:
        yield UNPINNED, _unpinned_finding(by_tag, subject)


def _offered(running: list[Container], subject: str) -> Iterator[tuple[str, Finding]]:
    """The one row of the update that moves ``running``, while it asks anything of anyone here."""

    lead = _lead(running)
    if (state := update_state(lead)) is None:
        return
    # One that waits on someone outside, or on its machine's setup, asks nothing
    # of anyone here: its pages say why. One whose work a person set going is under way is its
    # workflow instance's row until that work ends, and a fix HQ proposed is
    # the row of the finding it was pressed on. One read too long ago waits
    # on HQ's next read, which its machine's own finding asks for. One that a
    # release under way applies already is that run's.
    fixes = state.row is not None and state.row.finding
    if not (
        fixes
        or _held_on_github(lead, state)
        or state.approval.waits
        or state.flow.unread
        or _set_going(state)
        or (state.kind == UpdateKind.MERGED and all(map(releasing_now, running)))
    ):
        yield UPDATE, _update(running, subject, state)


@projected
def _moved_together() -> dict[str, list[Container]]:
    """The containers each change HQ moves through its steps moves, by its
    way: one row, however many images and machines it moves."""

    moved: dict[str, list[Container]] = {}
    for item in containers():
        if (state := update_state(item)) is not None and state.workflow and has_update(item):
            moved.setdefault(state.way, []).append(item)
    return {way: sorted(items, key=lambda item: not item.running.watcher) for way, items in moved.items()}


_UPDATE_LEVELS = (
    Level(Tone.ATTENTION, "a newer release of a container's image is out, or its settings changed"),
    Level(Tone.SERIOUS, "a container anyone may reach has a serious vulnerability the newer release fixes"),
)


def _update(running: list[Container], subject: str, state: UpdateState) -> Finding:
    """The one move of a change, carrying what it fixes of what runs, and
    as urgent as that is where it is more than the move."""

    plan = state.plan
    upgrade = _upgrade(running, plan, state)
    severity = Tone.ATTENTION
    vulnerable = [item.standing for item in running if item.standing.state == VULNERABLE]
    if vulnerable and not state.settings:
        standing = next((each for each in vulnerable if each.serious), vulnerable[0])
        severity, reached = _urgency(running, standing)
        # An open pull request's facts already say what it fixes.
        labels = {label for label, _value in upgrade["evidence"]}
        upgrade["evidence"] = (
            *upgrade["evidence"],
            *((("Fixes", plan.fixes_said.short),) if plan is not None and "Fixes" not in labels else ()),
            ("Worst severity", capfirst(standing.worst)),
            ("Exposure", reached),
        )
    # Once a press is asked, its card says where that stands, as its way
    # words it; while its run is under way, the run's own standing says it.
    lines = state.lines
    asked = lines is not None and (state.flow.at_work or lines.failed)
    # The row holds the press, so it says what else that press releases too, which opening a pull request does not.
    releases = state.offered is not None and state.offered.capability != OPENS_PULL
    changes = state.update.files or () if state.update is not None else ()
    also = beside_said(tuple(running), releasing(tuple(running), changes)) if releases else ""
    said = (
        prose(_way_said(state), ended(capfirst(also)))
        if asked and state.working is None
        else str(dotted(_moves_said(running, state), also, state.words))
    )
    # A merge not yet applied is looked into at the commit its host is asked to apply.
    merged = state.action.target["head_sha"] if state.kind == UpdateKind.MERGED and state.action else ""
    return _found(
        running,
        subject,
        crossed=level_at(_UPDATE_LEVELS, severity),
        claim=UPDATE_FLOW.about(state) if state.workflow else f"Update {_names(running)}",
        names_itself=True,
        gist=said,
        instance=f"{UPDATE_FLOW.name}:{state.way}" if state.workflow else "",
        look_into=LookInto(revision=merged),
        **upgrade,
    )


def _urgency(running: list[Container], standing: ImageStanding) -> tuple[Tone, str]:
    """How urgent what a move fixes of ``standing`` is, by what reaches ``running``, and that reach."""

    exposed, reached = _reach(running)
    return (
        Tone.worst((Tone.ATTENTION, status_at(Tone.SERIOUS if standing.serious else Tone.ATTENTION, exposed))),
        reached,
    )


def _moves_said(running: list[Container], state: UpdateState) -> str:
    """What the update moves, each app named only where it moves several."""

    if state.kind == UpdateKind.DEPLOYS:
        return f"Commit {short_commit(_head(running[0]))}"
    moves = moves_of(state)
    return ", ".join(f"{move.what} {move.said}" if len(moves) > 1 else move.said for move in moves)


def _set_going(state: UpdateState) -> bool:
    """Whether work a person set going moves ``state``'s update: its
    workflow instance is listed, from their press until its outcome was
    shown (``instances.OUTCOME_SHOWN``), its last step included, and no
    step waits on that person's press, which this finding offers."""

    return state.flow.yours is None and f"{UPDATE_FLOW.name}:{state.way}" in instances()


def _head(item: Container) -> str:
    """The commit at the head of the default branch of the repository that deploys ``item``'s image."""

    return str((item.standing.repository.head or {}).get("sha") or "")


def _held_on_github(item: Container, state: UpdateState) -> bool:
    """Whether GitHub holds a run of the commit ``item``'s update deploys for
    a reviewer: that run's own finding (``github-waiting``) says the update and
    leads to the one decision. A run held for an older commit leaves this
    one to say the newer."""

    if state.kind != UpdateKind.DEPLOYS:
        return False
    head = _head(item)
    return bool(head) and any(run.get("sha") == head for run in item.standing.repository.waiting or ())


def asks_you(running: list[Container]) -> bool:
    """Whether a vulnerable version no update moves asks something of you:
    the internet may reach it. Otherwise its page says what is known and
    there is nothing to do yet."""

    return any(exposure_of_container(item).level in (OPEN, UNKNOWN) for item in running)


def _names(running: list[Container]) -> str:
    return ", ".join(_called(running))


def _called(running: list[Container]) -> list[str]:
    """Each by its name, with its machine where two share one."""

    names = Counter(item.running.name for item in running)
    return [
        str(dotted(item.machine.name, item.running.name)) if names[item.running.name] > 1 else item.running.name
        for item in running
    ]


def _lead(running: list[Container]) -> Container:
    """The container whose page plans the image's upgrade: the first HQ watches."""

    return next((item for item in running if item.running.watcher), running[0])


def _found(running: list[Container], subject: str, **said: Any) -> Finding:
    """A finding about one image or one change: each container it is of and each machine,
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
            *(
                ("Container", replace(item.link, label=Quoted(name)))
                for item, name in zip(running, _called(running), strict=True)
            ),
            *(
                ("Machine", entity_link("machine", name))
                for name in dict.fromkeys(item.machine.name for item in running)
            ),
            *said.pop("evidence", ()),
        ),
        **_read(running),
        primary=primary,
        offers=offers,
        **said,
    )


def _containers() -> ActionLink:
    return opens_its_kind("Open containers", reverse("control_plane:containers"))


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
    worth making (``has_update``)."""

    lead = _lead(running)
    # HQ plans only what it watches; the containers page stands in for any other.
    page = opens("Upgrade plan", f"{lead.url}#upgrade") if plan is not None and lead.running.watcher else _containers()
    if state is None and (state := update_state(lead)) is not None and state.settings:
        # An update of its settings moves no image: it is another card's.
        return {"primary": page}
    # An image built on its host offers whatever its repository's state does.
    if state is None or (not lead.standing.built_here and not has_update(lead)):
        return {"primary": page}
    evidence = (
        *(state.update.evidence if state.update else ()),
        *(_risk(plan) if plan else ()),
        *_way(state),
    )
    if state.kind == UpdateKind.BY_HAND and plan is not None:
        return {"primary": page, "steps": _by_hand(running, plan), "evidence": evidence}
    primary = state.opens if state.workflow else state.step
    if state.flow.at_work and state.lines:
        # Its own work's line says where it stands; the row opens the whole update.
        return {"primary": primary, "remedy": Yours(UNLESS_STALLED), "evidence": evidence}
    if (held := state.approval.held) and (press := state.yours) is not None:
        # Its press, drawn unusable, says what holds it back.
        return {"primary": primary, "steps": (press.remedy,), "evidence": evidence}
    if held:
        # What holds it back is what to clear, so it is the one step, said once.
        return {
            "primary": primary,
            "remedy": Yours(Do(held.said, label=state.approval.clears or state.approval.stands or held.said)),
            "evidence": evidence,
        }
    if (offered := state.offered) is None:
        # No press of the person's moves it now: where its way stands is the one step.
        said = Do(_way_said(state), label=state.lines.claim if state.lines else "")
        return {"primary": primary, "remedy": Yours(said), "evidence": evidence}
    return {"primary": primary, "evidence": evidence, "steps": (offered.remedy,)}


def _way(state: UpdateState) -> tuple[Fact, ...]:
    """Where what HQ was asked stands, as its way says it among a finding's facts."""

    lines = state.lines
    return (*lines.stopped, *lines.facts) if lines is not None else ()


def _way_said(state: UpdateState) -> str:
    """Where what HQ was asked stands, as its way says it in a sentence."""

    lines = state.lines
    return prose(ended(lines.claim), lines.explanation) if lines is not None else ""


def _held_back(standing: ImageStanding, plan: Plan | None) -> str:
    """The release that fixes a vulnerable version, else why it has no
    upgrade to make, as the end of its title."""

    known = len(standing.known_vulnerabilities)
    them = agreed(known, "it", "them")
    if plan is not None and plan.fixes and not standing.held_back:
        return f", and {plan.target_tag} fixes {them if len(plan.fixes) == known else len(plan.fixes)}"
    return f", and {standing.held_back or f'no release fixes {them} yet'}"


def _risk(plan: Plan) -> tuple[tuple[str, str], ...]:
    """The upgrade's risk, where it is high enough to weigh before moving."""

    return (("Upgrade", plan.risk_said),) if plan.risk == HIGH else ()


def _advisory(running: list[Container], subject: str, plan: Plan | None) -> Finding:
    """What is known against a version whose fixing release is no move to
    make, or one a person makes by hand, said once however many advisories."""

    standing = running[0].standing
    fixed = fixed_in(patched for advisory in standing.advisories for _vulnerable, patched in advisory.vulnerabilities)
    urgency, reached = _urgency(running, standing)
    upgrade = _upgrade(running, plan)
    upgrade["evidence"] = (
        *upgrade.get("evidence", ()),
        ("Worst severity", capfirst(standing.worst)),
        *((("Fixed in", fixed),) if fixed else ()),
    )
    return _found(
        running,
        subject,
        crossed=level_at(_ADVISORY_LEVELS, urgency if has_update(_lead(running)) else Tone.ATTENTION),
        claim=f"{standing.label} has {standing.summary}{_held_back(standing, plan)}",
        gist=reached,
        **upgrade,
    )


_ADVISORY_LEVELS = (
    Level(Tone.ATTENTION, "a container's vulnerable version has no pull request that moves it"),
    Level(Tone.SERIOUS, "a container anyone may reach has a serious vulnerability a newer release fixes"),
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
        claim=f"{running[0].running.image} runs by tag alone",
        evidence=tuple(("Pin it as", Code(pin)) for pin in pins),
        steps=_compose_steps(running, _pin),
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
                label="Deploy HQ",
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
        services = [item.service for item in members]
        start = (
            ByHand.on(
                machine,
                "Start container",
                "docker compose "
                + " ".join(f"-f {shlex.quote(path)}" for path in files)
                + " up -d "
                + " ".join(shlex.quote(service) for service in services),
                Why.NO_COMMAND,
            )
            if files and all(services)
            else ()
        )
        if start:
            steps.append(
                Do(
                    ended(f"On {machine}, set the image of {names} in {_sets_image(files)}"),
                    value=f"image: {wanted}",
                    label="Set image",
                )
            )
            steps.extend(start)
        else:
            steps.append(
                Do(
                    f"On {machine}, set the image of {names} where it is defined, then start it again.",
                    value=f"image: {wanted}",
                    label="Set image",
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
        # How a container is run is a fault of one that runs.
        if item.running.seen.state.running and (node := Kind.MACHINE.of(item.machine.name)) in machines:
            yield Measured(
                measurement=item.hardening,
                name=item.running.name,
                node=node,
                part=item.running.name,
                reach=partial(_reached, item),
                **_read([item], standing=False),
            )


def _reached(item: Container, severity: Tone) -> tuple[Tone, str]:
    level, reached = _reach([item])
    return status_at(severity, level), reached


def _reach(running: list[Container]) -> tuple[Exposed, str]:
    """What reaches the most exposed of ``running``, and the sentence that says so.

    What ranks a finding: the same problem is urgent where the internet
    reaches it and information where nothing routes to it.
    """

    exposure = min((exposure_of_container(item) for item in running), key=lambda found: LEVELS.index(found.level))
    return exposure.level, ended(exposure.sentence)


def _hardening_help(check: Check, subjects: tuple[Measured, ...]) -> Help:
    helps = [help_for(about.measurement.subject, check) for about in subjects]
    return Help(fixes=tuple(fix for help in helps for fix in help.fixes))


# Only the checks it raises; the rest are notes on the container's page.
HARDENING_STANDARD = Standard(
    name=HARDENING,
    title="Container hardening",
    levels=(
        Level(Tone.SERIOUS, "a container anyone may reach fails a serious hardening check"),
        Level(Tone.ATTENTION, "a container behind a login or on the tailnet fails a serious hardening check"),
        Level(Tone.NEUTRAL, "nothing routes to the container"),
    ),
    checks=tuple(check for check in STANDARD if check.raised_by == HARDENING),
    subjects=_on_machines,
    raises=Per.SUBJECT,
    remedy=Yours(Do("Make the compose change the container's page shows.", label="Edit compose file")),
    primary=_containers,
    helps=_hardening_help,
)

# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        ADVISORY,
        "Image advisories",
        _ADVISORY_LEVELS,
        _images(ADVISORY),
        gathered=True,
        remedy=Yours(Do("Upgrade once a release has no advisory.", label="Upgrade release")),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    FindingRule(
        UPDATE,
        "Image updates",
        _UPDATE_LEVELS,
        _images(UPDATE),
        gathered=True,
        remedy=Yours(Do("Move it to the newer release.", label="Upgrade release")),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    FindingRule(
        UNPINNED,
        "Image run by tag alone",
        (Level(Tone.ATTENTION, "a container a repository declares runs a registry image by its tag, with no digest"),),
        _images(UNPINNED),
        gathered=True,
        remedy=Yours(Do("Pin it by digest in its compose file, then recreate it.", label="Pin digest")),
        card=CONTAINERS_CARD,
        tools=("portainer",),
    ),
    HARDENING_STANDARD.rule(card=CONTAINERS_CARD, tools=("portainer",)),
)
