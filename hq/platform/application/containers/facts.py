"""What HQ says of a container and of the image it runs, each fact once: its
page's band, every table's cell and the containers page's band draw these."""

from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from django.utils.text import Truncator, get_text_list

lazy from hq.domains.control_plane.cells import change

from ..card_items import Answer
from ..display_words import Code
from ..entity_links import EntityLink, entity_link
from ..figured import Figure
from ..labels import Commit, Listed, capfirst, dotted, human_bytes
from ..linked import Linked
from ..moments import moment, when, when_day
from ..quoted import Quoted
from ..tables import Cell, Fact, Field, Said, codes
from ..tone import Phrase, Tone
from ..ui import counted, ended, measured
from ..web_addresses import web_url
from .running import BUILT_HERE, Container, ImageStanding
from .tally import Tally
from .words import UP_TO_DATE
lazy from ..app_updates import update_said
lazy from ..outward_links import site_of
lazy from ..service_list import listed_service

if TYPE_CHECKING:
    from hq.domains.control_plane.container_views import WatchedContainer
    from hq.domains.control_plane.observations.portainer import RuntimeMount
    from hq.domains.control_plane.observations.public_registry import VulnerabilityFinding

    from ..machines import Machine, Running
    from ..pages import PageAction
    from .usage import Usage


def _pinned(standing: ImageStanding) -> str:
    return "Pinned by digest" if standing.pinned else BUILT_HERE if standing.built_here else "Tag only"


def _dated(word: str, at: Any) -> str | None:
    """A word and its day ("built Oct 3"); nothing where no day is known."""

    return f"{word} {when_day(at)}" if at else None


def _image(standing: ImageStanding) -> Cell:
    unpinned = "" if standing.built_here else "It runs whatever the tag pointed at when it was pulled."
    held = Cell(
        "Pinned" if standing.pinned else _pinned(standing),
        tip="Pinned to its digest, so a moved tag does not change it." if standing.pinned else unpinned,
    )
    under = Cell.saying(Listed(standing.tag or "No version tag", held, _dated("built", standing.built)))
    return Cell(Code(standing.image.short), readout=True, lines=(replace(under, muted=True),))


IMAGE = Field[ImageStanding]("Image", _image, kind="identifier", drop=5)


def _serves(hostnames: Iterable[str]) -> Fact:
    """Each name it serves by its own page, then the site itself."""

    return Fact(
        "Serves",
        Listed(
            *(
                Listed(entity_link("service", name), Cell("Open", site, external=True) if site else None, join="spaced")
                for name in hostnames
                for site in (site_of(listed_service(name)),)
            )
        ),
    )


def container_band(
    container: WatchedContainer, running: Running, standing: ImageStanding, machine: Machine | None
) -> tuple[Fact, ...]:
    """One running container's band: its state, the version it runs, its
    update as its row says it, and what is known against it. HQ's own image
    answers the last two from the GitHub App's reading of its repository."""

    item = container.item
    up = (item.uptime if item else "") or running.uptime or running.status or "No status"
    where = Listed("on", machine.link, join="spaced") if machine else None
    checked = capfirst(running.check.said) if running.check else None
    state = Phrase(running.state.label, running.state.tone)
    known = (
        Fact("State", state, (up, Listed(checked, where)), icon="activity"),
        Fact(
            "Version",
            Code(standing.tag) if standing.tag else "No version tag",
            (
                Cell(standing.image.short, cut=True, tip=Code(standing.image.exact)),
                Listed(_pinned(standing), _dated("built", standing.built)),
                Phrase("Its tag now points to a newer image.", Tone.ATTENTION) if standing.moved_to else None,
            ),
            icon="layers",
        ),
    )
    if standing.repository:
        return (*known, *_from_repository(standing.repository))
    return (
        *known,
        _update(container, standing),
        Fact("Known vulnerabilities", standing.vulnerabilities_said, icon="shield"),
    )


def _from_repository(repository: Any) -> tuple[Fact, Fact]:
    deploy = repository.running
    deployed = (
        Listed(Commit(deploy.sha, f"{repository.url}/commit/{deploy.sha}"), moment(deploy.created_at))
        if deploy
        else None
    )
    # Where no release is known to run, how the last deploy stands says why.
    said = repository.verification_said or ("Deployed" if deploy else repository.production_said or "No deploy found")
    return (
        Fact("Production deploy", said, (deployed, ended(f"From {repository.name}")), icon="deploy"),
        Fact("Security", repository.alerts_said, repository.alerts_detail, url=repository.alerts_url, icon="shield"),
    )


def _update(container: WatchedContainer, standing: ImageStanding) -> Fact:
    """Its update, the version it moves to linked to what its release says."""

    # As its row and its finding say it.
    state, update = container.state, update_said(container.item) if container.item else standing.update_said
    said: Cell | Phrase = update
    if state and state.target:
        release = state.plan.release if state.plan else None
        said = Cell(update, readout=True).leading_to(release.url if release else "")
        lines: tuple[Any, ...] = (_dated("Released", release and release.published_at), state.later_said)
    else:
        noted = not update.tone and standing.update_state != UP_TO_DATE
        lines = (standing.update_note if noted else None,)
    return Fact("Update", said, (*lines, container.workflow, Cell.reading(reading=standing.reading)), icon="deploy")


def containers_band(tally: Tally, machines: int, reading: Any) -> tuple[Fact, ...]:
    """Every container, counted: how many run, are known vulnerable, have an update and are pinned."""

    unchecked = f"{tally.unchecked} of {tally.count.total} cannot be checked" if tally.unchecked else None
    images = f"in {counted(tally.vulnerable_images, 'image')}" if tally.vulnerable else None
    unfixed = tally.unfixed_said if tally.vulnerable and tally.unfixed else None
    current = measured(tally.up_to_date, "up to date") if tally.update_available and tally.up_to_date else ""
    unknown = measured(tally.update_unknown, "unknown") if tally.update_unknown else ""
    known = ", ".join(filter(None, (current, unknown)))
    every = tally.pinned == tally.pulled
    return (
        Fact("Containers", tally.count.said, f"on {counted(machines, 'machine')}", icon="container"),
        Fact("Known vulnerabilities", tally.vulnerable_said, dotted(images, unfixed, unchecked), icon="shield"),
        Fact("Updates", tally.updates_said, Listed(known or None, Cell.reading(reading=reading)), icon="deploy"),
        Fact("Pinned", tally.pinned_said, "All by digest" if every else "The rest run by tag", icon="lock"),
    )


def upgrade_facts(standing: ImageStanding, plan: Any) -> tuple[Fact, ...]:
    """What moving it by hand to a newer release takes."""

    release = plan.release
    digest = plan.target_digest
    exact = (
        Cell(Code(Truncator(digest).chars(20)), muted=True, tip=Code(digest)) if digest else "Exact build not read yet"
    )
    target = Cell(plan.target_tag, readout=True).leading_to(release.url if release else "")
    return (
        Fact("To", target, Listed(exact, _dated("released", release and release.published_at)), icon="deploy"),
        Fact("Fixes", plan.fixes_said if standing.known_vulnerabilities else None, icon="shield"),
        Fact("Data", plan.data_said, icon="layers"),
        Fact("Checks after", plan.verified_said, icon="check-circle"),
    )


def source_facts(item: Container, managed: Any, edit: PageAction | None) -> tuple[Fact, ...]:
    """What its image is built from and by, and what its publisher lists in it."""

    standing = item.standing
    made = standing.provenance
    if web_url(standing.source):
        source = Listed(
            Linked(standing.upstream, standing.source), Cell(standing.source_known_by, muted=True), join="spaced"
        )
    elif managed:
        source = Listed(
            Linked(managed.repository, managed.url), Cell(Quoted(f"compose/{managed.app}"), muted=True), join="spaced"
        )
    else:
        source = Listed(Linked("Name the source", edit.url) if edit else "Unknown")
    unsaid = "The image does not say" if not web_url(standing.source) and not managed else ()
    commit: Said = Commit(item.commit, item.commit_url) if item.commit_url else None
    if commit and standing.repository and item.commit == standing.repository.deployed_sha:
        commit = "the commit production runs"
    by = Linked("a workflow run", made.builder) if made and web_url(made.builder) else None
    built_on = standing.built_on or ((standing.base.name,) if standing.base else ())
    said = ((word, each) for word, each in (("at", commit), ("by", by), ("on", built_on and codes(built_on))) if each)
    built = Listed(*(part for pair in said for part in pair), join="spaced")
    lister = "Listed for the image it is built on" if standing.base else "Listed by its publisher"
    checked = Listed(
        f"{lister}, checked against" if standing.checked else lister,
        *((Linked("OSV", "https://osv.dev"), when(standing.checked_at)) if standing.checked else ()),
        join="spaced",
    )
    unlisted = standing.attestations_read
    project = item.project
    return (
        Fact("Built from", source, unsaid),
        Fact("Project", entity_link("project", project.slug, label=project.name) if project else None),
        Fact("Built", built) if built.items else Fact("Provenance", "None from its publisher" if unlisted else None),
        Fact("Packages", standing.packages, checked)
        if standing.packages
        else Fact("Packages", "None listed by its publisher" if unlisted else None),
        Fact("Known in them", _known_said(standing) if standing.findings else None),
    )


def _known_said(standing: ImageStanding) -> Answer:
    """What is known against its packages, in the words its row says it, over every one."""

    said = standing.vulnerabilities_said
    return replace(said, each=tuple(map(_known, standing.findings)))


def _more(count: int) -> Phrase | Figure | None:
    return measured(count, "more") if count > 0 else None


def _known(finding: VulnerabilityFinding) -> Listed[Said]:
    """One advisory against a package it holds, and the release that fixes it."""

    moves = finding.installed, get_text_list(list(finding.fixed), "or")
    return Listed(
        Linked(finding.id, finding.url),
        Cell(Quoted(finding.package), muted=True),
        replace(change(*moves) if finding.fixed else Cell(Quoted(moves[0])), muted=True),
        Cell(finding.severity, muted=True),
    )


def runtime_facts(item: Container) -> tuple[Fact, ...]:
    """Where it is defined, what it opens and mounts, and what it uses beside its limits."""

    running, usage, posture = item.running, item.usage, item.posture
    shared = item.shared_mounts
    unread = [str(each.check.label) for each in posture.results if each.state == "unavailable"]
    return (
        Fact("Defined in", Listed(Quoted(running.stack) if running.stack else None, *map(Code, item.compose_files))),
        Fact("Ports", running.published),
        _serves(item.serves),
        Fact("Mounts", tuple(_mount(mount, shared.get(mount.source, ())) for mount in item.mounts or ())),
        *(_usage(usage) if usage else ()),
        Fact(
            "Checks not read", replace(Cell.saying(posture.unread), tip="\n".join(unread)), "Until its runtime is read"
        )
        if posture.measured < len(posture.results)
        else Fact("Checks not read"),
    )


def _mount(mount: RuntimeMount, others: tuple[EntityLink, ...]) -> Listed[Said]:
    at = mount.destination
    named = isinstance(called := mount.called, Code)
    also = Listed("also", *others[:3], _more(len(others) - 3), join="spaced") if others else None
    return Listed(
        change(called, at, code=True, word="mounted at") if named else Listed(called, "at", Code(at), join="spaced"),
        Cell("read-only", muted=True) if mount.read_only else None,
        also,
    )


def _usage(usage: Usage) -> tuple[Fact, Fact]:
    taken = usage.cpu_percent
    limited = f"{measured(usage.memory_of_limit, '%', -1)} of its {human_bytes(usage.memory_limit)} limit"
    return (
        Fact(
            "Memory",
            human_bytes(usage.memory),
            (capfirst(usage.memory_basis), limited if usage.memory_limit else "No limit"),
        ),
        Fact(
            "CPU",
            "Not measured yet" if taken is None else f"{measured(taken, '%', -1)} of one core",
            (
                "Measured once HQ has read it twice" if taken is None else None,
                f"Limit {measured(usage.cpu_limit, 'CPUs', -2)}" if usage.cpu_limit else "No limit",
            ),
        ),
    )


def declared_facts(container: WatchedContainer) -> tuple[Fact, ...]:
    """A watched container HQ has no image standing for: where it runs and how it last stood."""

    machine, running, standing = container.machine, container.running, container.standing
    role = Cell(machine.role, muted=True) if machine and machine.role else None
    return (
        Fact("Runs on", Listed(machine.link, role, join="spaced") if machine and not standing else None),
        *(_last_read(running, standing) if running else (Fact("State", "Not read yet"),)),
        _serves(container.serves),
    )


def _last_read(running: Any, standing: ImageStanding | None) -> tuple[Fact, ...]:
    said = Cell(running.status, muted=True) if running.status else None
    return (
        Fact("State", None if standing else Listed(Cell.state(running.state), said, join="spaced")),
        Fact("Image", None if standing else Cell(running.image_label, readout=True)),
        Fact("Publishes", running.published),
        Fact("Reading", Cell.reading(at=running.observed_at)),
        Fact(
            "Run by",
            Cell(Code(running.unit), readout=True, data={"run-by-unit": running.unit}) if running.unit else None,
            "Start, Stop and Restart go through this systemd unit.",
        ),
    )
