"""HQ as a subject: what it runs, where, how it is doing, what it can see and
what is wrong with it.

The page about HQ and the ``hq`` resource are this one projection. Nothing in
it is configured: ``release``, ``hq_self``, ``work`` and ``sight`` derive each
part, and a reading that could not be taken is said, never filled in.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Annotated, Any, TypedDict

from hq.platform.application.labels import dotted

from ..answers.page import ResourceCollection
from ..card_items import Answer
from ..describe import Describe, listed
from ..integration_specs import ListRead, ResourceSpec
from ..labels import Listed
from ..projection import page_of, projection_scope
from ..resources import EmptyQuery
from ..tables import Cell, Fact
from ..tone import Phrase, Tone
from ..ui import counted, urgencies
from .release_part import Release, RunningRelease, release, release_tile, repository as repository_of, running_release
from .sight_part import KEYLESS, HqSight, ReadingCounts, reading_counts, sight, sight_tile
from .work_part import (
    OwnWork,
    PassCosts,
    Renderer,
    Work,
    WorkUnit,
    own_work,
    pass_costs,
    passes_drawn,
    work,
)
lazy from .. import automation_findings, hq_self, releases
lazy from ..controller_page import controller_keys
lazy from ..entity_links import entity_link
lazy from ..findings import backup as backup_findings
lazy from ..findings.derived import finding_key
lazy from ..findings.told import HQS_PROBLEM
lazy from ..hq_self import hq_hostnames, own_machine, site_label
lazy from ..notification_sources import notifying_findings
lazy from ..page_reads import here
lazy from ..problems import About, grouped, problems_by_part
lazy from ..records import commands as records
lazy from ..request.path import request_path
lazy from ..security import Capability, Principal

if TYPE_CHECKING:
    from ..findings.told import Told


@dataclass(frozen=True, slots=True)
class HQContext:
    label: str
    status: tuple[str, str]
    release: Release
    machine: Any = None
    container: Any = None
    work: Work = field(default_factory=Work)
    sight: HqSight = field(default_factory=HqSight)
    passes: PassCosts = field(default_factory=pass_costs)
    problems: tuple[Told, ...] = ()
    # The part of the page each problem is about, beside it in ``problems``.
    parts: tuple[str, ...] = ()
    request_path: Any = None

    @property
    def problems_in(self) -> dict[str, tuple[Told, ...]]:
        """The problems about each part of the page, by part."""

        return grouped(zip(self.parts, self.problems, strict=True))

    @property
    def framed(self) -> tuple[Told, ...]:
        """The problems its page frames above its parts: the urgent ones, and those about what it sees, which has no part there."""

        return tuple(
            item for part, item in zip(self.parts, self.problems, strict=True) if part == SIGHT or _urgent(item)
        )

    @property
    def filed(self) -> dict[str, tuple[Told, ...]]:
        """The rest, by the part of its page each is drawn under."""

        return {
            part: tuple(item for item in self.problems_in.get(part, ()) if not _urgent(item))
            for part in (RELEASE, WHERE, REACH, WORK)
        }

    @property
    def route(self) -> Any:
        """How the request reached HQ, as its page draws it: the container's
        step without its reading, since the band says its uptime and commit
        and the release section its standing."""

        if self.request_path is None:
            return None
        route = self.request_path.route
        return replace(
            route, hops=tuple(replace(hop, detail="") if hop.step == "container" else hop for hop in route.hops)
        )

    @property
    def where_facts(self) -> tuple[Fact, ...]:
        """Its container: how it is doing and how it is run."""

        if (container := self.container) is None:
            missing = Fact("Container", Cell("Not found", muted=True))
            return (missing,) if here(("portainer",)) else ()
        running, runtime, hardening = container.running, container.runtime, container.hardening
        health = (runtime and runtime.health) or (running.check and running.check.said) or running.status
        restarts = counted(runtime.restart_count, "restart") if runtime else None
        unmet = (Cell(str(result.check.unmet), muted=True) for result in hardening.unmet)
        return (
            Fact("Container", running.name, url=container.url),
            Fact("Health", Listed(health, restarts)),
            Fact("Security checks", (hardening.passing, *unmet)),
        )

    @property
    def release_facts(self) -> tuple[Fact, ...]:
        return self.release.facts(self.container)

    @property
    def tiles(self) -> tuple[Fact, ...]:
        """The summary band, each figure led by the problems about its part,
        else by its own reading."""

        problems = self.problems_in
        return tuple(
            _worse(tile, problems.get(part, ()))
            for part, tile in (
                (RELEASE, release_tile(self.release)),
                (WHERE, _runs_tile(self)),
                (REACH, _reach_tile(self)),
                (SIGHT, sight_tile(self.sight)),
            )
            if tile
        )


def hq_context(request: Any = None, *, principal: Principal) -> HQContext:
    """HQ as the page and the resource say it to ``principal``, for ``request`` when there is one."""

    with projection_scope():
        return _context(request, principal)


def _context(request: Any, principal: Principal) -> HQContext:
    container, machine = _where_it_runs()
    path = request_path(request) if request is not None else None
    found = _problems(machine, container, principal, reached=path is not None)
    problems = tuple(item for _, item in found)
    return HQContext(
        label=site_label() or "HQ",
        status=status(problems),
        release=release(container),
        machine=machine,
        container=container,
        work=work(),
        sight=sight(),
        problems=problems,
        parts=tuple(part for part, _ in found),
        request_path=path,
    )


def _where_it_runs() -> tuple[Any, Any]:
    container = hq_self.own_container()
    return container, container.machine if container is not None else own_machine()


# ----- Problems ------------------------------------------------------------------


def hq_problems(principal: Principal) -> tuple[Mapping[str, Any], ...]:
    """The open problems about HQ that ``principal`` may read: the ones this
    record lists, which HQ's own service's health reads too."""

    container, machine = _where_it_runs()
    return tuple(item for _, item in _problems(machine, container, principal, reached=False))


RELEASE, WHERE, REACH, SIGHT, WORK = "release", "where", "reach", "sight", "work"


def _problems(machine: Any, container: Any, principal: Principal, *, reached: bool) -> tuple[tuple[str, Told], ...]:
    """Notifications' open items about HQ that ``principal`` may read, each with the part of the page it
    belongs under: the repository under the release, the machine and
    container under where it runs, its hostnames under how it was reached (or
    where it runs, when no request says how), the controller under what it
    can see."""

    urls = [machine.url if machine is not None else ""]
    if container is not None:
        urls.append(container.url)
        if container.project is not None:
            urls.append(container.project.get_absolute_url())
    names = [entity_link("service", name).url for name in hq_hostnames()]
    # A controller has no page of its own, so its findings are found by key,
    # and so are those about HQ's own work: its playbook workers and its
    # off-site backup. They are Notifications' own findings, which each item
    # drawn is raised from and narrowed to ``principal`` by.
    found = notifying_findings()
    keys = controller_keys(found)
    work = (automation_findings.RULE, backup_findings.RULE)
    work_keys = [finding_key(finding) for finding in found if finding.rule in work]
    repository = repository_of(container)
    return problems_by_part(
        {
            RELEASE: About(under=(repository.url,) if repository is not None else ()),
            WHERE: About(urls=urls if reached else urls + names, parts=_parts(container)),
            REACH: About(urls=names if reached else ()),
            SIGHT: About(keys=keys),
            WORK: About(keys=work_keys),
        },
        principal,
    )


def _parts(container: Any) -> tuple[str, ...]:
    """What an item about HQ's own container may be about: the container."""

    return (container.running.name,) if container is not None else ()


def _urgent(item: Told) -> bool:
    """Whether it is urgent, a notice never so."""

    return item["tone"] == Tone.SERIOUS and not item["notice"]


def status(problems: Iterable[Mapping[str, Any]]) -> tuple[Tone, str]:
    """How HQ is doing, in the tone of its worst problem someone has to act on,
    with how many of each kind are open: "1 urgent · 1 needs attention"."""

    found = counts(problems)
    if not found:
        return Tone.GOOD, "Running"
    return found[0][0], str(dotted(*(words for _, words in found)))


def counts(problems: Iterable[Mapping[str, Any]]) -> tuple[tuple[Tone, str], ...]:
    """How many open problems of each tone someone has to act on, worst first,
    each in its words: ``(Tone.SERIOUS, "1 urgent")``."""

    return tuple((Tone(said.tone), said) for said in urgencies(item["tone"] for item in problems))


def _worse(tile: Fact, problems: Iterable[Mapping[str, Any]]) -> Fact:
    """``tile`` led by the problems about its part that ask something of a reader, counted in the worst one's tone."""

    acted_on = [tone for item in problems if (tone := Tone(item["tone"])).acted_on]
    if not acted_on or not isinstance(tile.value, Answer):
        return tile
    counted_here = Phrase(counted(len(acted_on), "problem"), Tone.worst(acted_on))
    return replace(tile, value=Answer.of(counted_here, tile.value.lead, *tile.value.worded))


def _runs_tile(found: HQContext) -> Fact | None:
    if found.machine is None:
        return None
    container = found.container
    running: list[str] = []
    if container is not None:
        state = container.running.state
        # A running container's uptime says it runs; any other state leads in its own tone.
        running = [*([] if state.running else [state.label]), f"Container {container.running.name}", container.uptime]
    return Fact("Runs on", Answer.of(found.machine.name, *running), url=found.machine.url, icon="server")


def _reach_tile(found: HQContext) -> Fact | None:
    path = found.request_path
    if path is None:
        return None
    said = Answer.of(path.connection.channel.label, path.disagreeing, path.confirmed)
    return Fact("Reached through", said, icon="network")


class RunsOn(TypedDict):
    machine: Annotated[str | None, Describe("The machine it runs on, by its name in `machines`; null when not known.")]
    container: Annotated[
        str | None,
        Describe("Its container, by its address in `containers`; null when no read of containers holds it."),
    ]


class HQPage(ResourceCollection):
    """HQ's open problems, beside what it runs, where, and what it does itself."""

    label: Annotated[str, Describe("The name this installation of HQ goes by.")]
    status: Annotated[
        str,
        Describe(
            f"How HQ is doing: {listed(Tone)}, that of its worst open problem an operator has to act on, "
            f"and `{Tone.GOOD}` with none."
        ),
    ]
    release: RunningRelease
    where: RunsOn
    work: OwnWork
    passes: PassCosts
    sees: ReadingCounts


def serialize_hq(found: HQContext) -> HQPage:
    """HQ as every adapter returns it: its open problems are the items."""

    container, machine = found.container, found.machine
    return {
        **page_of([HQS_PROBLEM.of(item) for item in found.problems]),
        "label": found.label,
        "status": found.status[0],
        "release": running_release(found.release),
        "where": {
            "machine": machine.name if machine is not None else None,
            "container": container.address if container is not None else None,
        },
        "work": own_work(found.work),
        "passes": found.passes,
        "sees": reading_counts(found.sight),
    }


def read_hq(*, principal: Principal) -> HQPage:
    """The ``hq`` resource: HQ as its own page says it to its principal."""

    return serialize_hq(hq_context(principal=principal))


class RecordCount(TypedDict):
    """How many records one domain holds."""

    resource: Annotated[str, Describe("The resource whose records these are.")]
    count: Annotated[int, Describe("How many records it holds that any reader may see.")]


def read_health() -> ResourceCollection:
    """The ``health`` resource: each record domain's count, read from the
    database, so an answer proves HQ and its database answer."""

    return page_of([{"resource": name, "count": count} for name, count in records.counts().items()])


__all__ = [
    "KEYLESS",
    "HQContext",
    "HqSight",
    "Release",
    "Renderer",
    "Work",
    "WorkUnit",
    "hq_context",
    "passes_drawn",
    "read_hq",
    "serialize_hq",
]


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "hq",
            "HQ",
            "HQ itself: its release, machine and container, its own work, how current its readings are and open problems.",
            Capability.READ,
            listing=ListRead(read_hq, EmptyQuery, HQS_PROBLEM.shape),
            web_route="hq_self",
            pass_principal=True,
        ),
        ResourceSpec(
            "health",
            "Health",
            "Whether HQ and its database answer, with how many records each domain holds.",
            Capability.READ,
            listing=ListRead(read_health, EmptyQuery, RecordCount),
        ),
        *releases.resources(),
    )
