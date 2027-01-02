"""Every running container, and whether what it runs is current and safe."""

from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, override

from django.views.generic import TemplateView

from hq.platform.application.display_words import Code
from hq.platform.application.labels import Listed, say
from hq.platform.application.page_body import Band, Empty, Section
from hq.platform.application.pages import PageMixin
from hq.platform.application.tables import Cell, Said
from hq.platform.application.ui import counted
from hq.platform.core.writes import Answer
lazy from hq.platform.application.app_updates import UpdateKind, has_update, managed_by, update_said, update_state
lazy from hq.platform.application.containers.facts import (
    container_band,
    containers_band,
    runtime_facts,
    source_facts,
    upgrade_facts,
)
lazy from hq.platform.application.containers.findings import UPDATE, asks_you
lazy from hq.platform.application.containers.running import VULNERABLE, containers, standing_of
lazy from hq.platform.application.containers.standard import HARDENING
lazy from hq.platform.application.containers.tally import tally
lazy from hq.platform.application.entity_links import declared_link
lazy from hq.platform.application.findings.model import CONTAINERS_CARD
lazy from hq.platform.application.instances import moving
lazy from hq.platform.application.machines import container_context
lazy from hq.platform.application.problems import About, beside, grouped, problems_by_part
lazy from hq.platform.application.resource_capabilities import offered_changes
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.application.sequence_steps import OPEN
lazy from hq.platform.application.site_servers import commits_link

from .change_views import QueuedPress
from .container_tables import every_container, last_reads, need_table
from .port_tables import container_ports

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.http import HttpRequest

    from hq.platform.application.app_updates import UpdateState
    from hq.platform.application.containers.running import Container, ImageStanding
    from hq.platform.application.entity_links import EntityLink
    from hq.platform.application.linked import Linked
    from hq.platform.application.page_body import Body, Part
    from hq.platform.application.pages import PageAction
    from hq.platform.application.upgrades import Plan

    from .models import ManagedResource


class WatchedContainer:
    """A watched container's page: which machine that name is, what it is
    doing and which services reach it (``container_context``), then whether
    what it runs is current and safe, how it is run, and what upgrading it
    would take: the same objects the containers page and the containers and
    upgrades resources serve, so none can disagree. One shape whether or not
    it runs, each part None or empty when nothing does, and each read as it
    is first asked for, so a part of the page asks for only its own."""

    def __init__(self, resource: ManagedResource, request: HttpRequest) -> None:
        self.resource, self.request = resource, request
        host = resource.spec.get("host", "")
        found = container_context(host, resource.spec.get("name", ""))
        self.running, self.machine, self.serves = found["running"], found["machine"], found["serves"]
        self._at = self.machine.name if self.machine else host, self.running.name if self.running else ""

    @cached_property
    def item(self) -> Container | None:
        if self.running is None:
            return None
        return next((each for each in containers() if (each.machine.name, each.running.name) == self._at), None)

    @cached_property
    def standing(self) -> ImageStanding | None:
        if self.item is not None:
            return self.item.standing
        return standing_of(self.running.image, *self._at) if self.running is not None else None

    @cached_property
    def state(self) -> UpdateState | None:
        """A move Renovate offers stands whether or not HQ can weigh it: an
        update open, a pin merged it does not run yet, a branch it holds."""

        state = update_state(self.item) if self.item is not None else None
        if state is None or state.plan is not None:
            return state
        return state if state.kind in (UpdateKind.OPEN, UpdateKind.MERGED, UpdateKind.HELD) else None

    @property
    def plan(self) -> Plan | None:
        return self.state.plan if self.state is not None else None

    @property
    def workflow(self) -> EntityLink | None:
        """What opens the workflow that moves it, whether or not its row is on the page."""

        return declared_link(OPEN, self.state.opens.url) if self.state is not None and self.state.workflow else None

    @property
    def managed(self) -> Any:
        """The repository whose Compose files build its image on its host."""

        return managed_by(self.item) if self.item is not None and self.item.standing.built_here else None

    @property
    def commits(self) -> Linked | None:
        """Where the host of its Compose files lists the commits of their folder."""

        held = managed_by(self.item) if self.item is not None else None
        return commits_link(held.repository, str(PurePosixPath(held.file).parent)) if held else None

    @property
    def edit(self) -> PageAction | None:
        """Where the operator names what its image is built from, when the image does not say."""

        key = self.resource.key
        return offered_changes([self.resource])[key].edit(key)

    @cached_property
    def moving(self) -> tuple[str, ...]:
        """Each workflow instance whose work acts on it, from under way until its outcome was shown."""

        return moving(self.item.url) if self.item is not None else ()

    @cached_property
    def problems(self) -> dict[str, tuple[Any, ...]] | None:
        """Notifications' rows about the container, each where its page draws it:
        a hardening one under Runtime and the rest its card holds under Source,
        each beside the notes of the checks no row there raises, and the others,
        its update's among them, above the page (``page``)."""

        if self.running is None:
            return None
        item, running, url = self.item, self.running, self.request.path
        parts = {"page": About(urls=(url,))}
        if item is not None:
            parts = {CONTAINERS_CARD: About(urls=(url,), cards=(CONTAINERS_CARD,)), **parts}
        principal = web_principal(self.request.user)
        found = grouped(problems_by_part(parts, principal))
        card = [(row["rule"], row) for row in found.get(CONTAINERS_CARD, ())]
        drawn = {rule for rule, _row in card}
        source = (
            *(row for rule, row in card if rule not in (HARDENING, UPDATE)),
            *(item.supply_chain.notes(principal, drawn) if item else ()),
        )
        runtime = (
            *(row for rule, row in card if rule == HARDENING),
            # How it is run is said of one that runs.
            *(item.hardening.notes(principal, drawn) if item and running.seen.state.running else ()),
        )
        page = (*(row for rule, row in card if rule == UPDATE), *found.get("page", ()))
        return {"page": beside(page, (*source, *runtime)), "source": source, "runtime": runtime}

    def upgrade(self, *, working: bool) -> Section | None:
        """What moving it to a newer release by hand would take, what it
        waits on first, where no repository moves it: an update HQ moves is
        its workflow's, whose page says this of it (``workflow_pages``). Read
        again with the estate while HQ is ``working`` on it."""

        plan = self.plan
        if self.item is None or self.state is None or plan is None or self.state.workflow:
            return None
        waits: tuple[Body, ...] = tuple(Cell(blocker.reason, muted=True) for blocker in plan.waits_on)
        return Section(
            "Upgrade",
            (*waits, Band(upgrade_facts(self.item.standing, plan))),
            aside=Listed(plan.change_label, f"{plan.risk} risk"),
            follows="estate" if working or self.moving else "",
        )

    def sections(self, home: EntityLink | None, upgrade: Section | None) -> tuple[Part | None, ...]:
        """What it runs and how it stands, what upgrading it would take, what
        it is built from and how it is run against the container standard.
        Its band names the machine it runs on only where the page's ``home`` does not."""

        item, running, standing, problems = self.item, self.running, self.standing, self.problems or {}
        if running is None or standing is None:
            return ()
        machine = self.machine if home is None or self.machine is None or home.url != self.machine.url else None
        parts: tuple[Part | None, ...] = (
            Section("Summary", Band(container_band(self, running, standing, machine))),
            Cell(
                say(t"Run by the systemd unit {Code(running.unit)}."),
                data={"run-by-unit": running.unit},
            )
            if running.unit
            else None,
        )
        if self.machine is not None:
            parts += container_ports(self.machine, running.name)
        if item is None:
            return parts
        chain = item.supply_chain
        registry = f"read from its public registry{' and OSV' if standing.checked else ''} without a login"
        return (
            *parts,
            upgrade,
            Section(
                "Source",
                source_facts(item, self.managed, self.edit),
                id="supply-chain",
                aside=Listed(
                    f"{chain.met} of {counted(chain.measured, 'check passes', 'checks pass')}"
                    if chain.measured
                    else None,
                    None if standing.built_here else registry,
                ),
                problems=problems.get("source", ()),
            ),
            Section(
                "Runtime",
                runtime_facts(item),
                id="how-it-runs",
                aside=Listed(
                    str(item.hardening.passing) if item.hardening.measured and running.seen.state.running else None,
                    Cell.reading(at=item.running.observed_at),
                ),
                problems=problems.get("runtime", ()),
            ),
        )


class ContainerListView(PageMixin, TemplateView):
    """Led by what to act on, as its finding judges it: a version with an
    update a repository holds, or a vulnerable one the internet may reach
    (``asks_you``), each once however many containers run it. Then every
    container, one row each."""

    page_title = "Containers"
    page_reads = ("portainer.container",)

    @override
    def body(self):
        found = containers()
        if not found:
            return (Empty("No containers yet."),)
        # The images' reading is as old as its oldest image's.
        aged = {at: item.standing.reading for item in found if (at := item.standing.read_at)}
        machines = len({item.machine.name for item in found})
        return (
            Section("Summary", Band(containers_band(tally(found), machines, aged[min(aged)] if aged else None))),
            *(
                Section(heading, need_table(heading, groups), aside=_running(groups))
                for heading, groups in self.needs(found).items()
            ),
            Section(
                "All containers",
                every_container(found),
                aside=_read_through(found),
            ),
        )

    def needs(self, found: Iterable[Container]) -> dict[str, list[dict[str, Any]]]:
        """Each image to act on, once however many containers run it, under why."""

        by_image: dict[str, list[Container]] = {}
        for item in found:
            by_image.setdefault(item.standing.label, []).append(item)
        # Each image to update offers the step its update stands on, as its
        # finding does, else says how the work HQ holds on it stands.
        back = self.request.get_full_path()
        needs: dict[str, list[dict[str, Any]]] = {"Update now": [], "No update yet": []}
        for running in by_image.values():
            lead, standing = running[0], running[0].standing
            state, moves = update_state(lead), has_update(lead)
            asks = standing.state == VULNERABLE and asks_you(running)
            # A newer release no repository holds is its row's to say, below.
            if not asks and (state is None or not moves or state.kind == UpdateKind.BY_HAND):
                continue
            group = {
                "standing": standing,
                "containers": running,
                "state": state,
                "plan": state.plan if state is not None else None,
            }
            if state is not None and moves:
                act, working = state.control(back), state.working
                # With no step to offer and no work under way, why it offers none.
                unoffered = "" if act or working else state.unoffered
                said = update_said(lead)
                needs["Update now"].append(
                    {**group, "said": said, "act": act, "working": working, "unoffered": unoffered}
                )
            else:
                needs["No update yet"].append(group)
        return needs


def _read_through(found: list[Container]) -> Listed[Said]:
    """Each connection that has not answered since it listed some of ``found``, and how old that listing is."""

    lines: list[Said] = []
    for link, age in last_reads(item.running for item in found):
        lines += [Listed[Said]("read through", link, join="spaced"), age]
    return Listed(*lines)


def _running(groups: list[dict[str, Any]]) -> str:
    """How many containers run the images of ``groups``, where that is not one each."""

    running = sum(len(group["containers"]) for group in groups)
    return counted(running, "container") if running != len(groups) else ""


class AppUpdatePressView(QueuedPress):
    """The one press an app update's state offers (``update_state``), asked
    through the command its route ``submits``; its card says how it went, or
    the page of the workflow it moves, where every step is watched."""

    answers = Answer.QUIET
    success_url_name = "control_plane:containers"
