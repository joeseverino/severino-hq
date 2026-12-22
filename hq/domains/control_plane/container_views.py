"""Every running container, and whether what it runs is current and safe."""

from typing import Any, override

from django.views.generic import TemplateView

from hq.platform.application.pages import PageMixin
from hq.platform.core.writes import Answer, CommandPress
lazy from hq.platform.application.app_updates import UpdateKind, has_update, managed_by, update_said, update_state
lazy from hq.platform.application.containers.facts import containers_band
lazy from hq.platform.application.containers.findings import UPDATE, needs_you
lazy from hq.platform.application.containers.running import VULNERABLE, containers, standing_of
lazy from hq.platform.application.containers.standard import HARDENING
lazy from hq.platform.application.containers.tally import tally
lazy from hq.platform.application.entity_links import declared_link
lazy from hq.platform.application.findings.derived import rule_of
lazy from hq.platform.application.findings.model import CONTAINERS_CARD
lazy from hq.platform.application.instances import acting_on, started
lazy from hq.platform.application.machines import container_context
lazy from hq.platform.application.problems import About, beside, grouped, problems_by_part
lazy from hq.platform.application.resource_capabilities import offered_changes
lazy from hq.platform.application.security import web_principal
lazy from hq.platform.application.sequence_steps import OPEN

from .container_tables import every_container, need_table


def container_detail(resource: Any, request: Any) -> dict[str, Any]:
    """A watched container's page: which machine that name is, what it is
    doing and which services reach it (``container_context``), then whether
    what it runs is current and safe, how it is run, and what upgrading it
    would take: the same objects the containers page and the containers and
    upgrades resources serve, so none can disagree. One shape whether or not
    it runs, each part None or empty when nothing does, so no reader indexes a
    key only a running container has."""

    found = container_context(resource.spec.get("host", ""), resource.spec.get("name", ""))
    running, machine = found.get("running"), found.get("machine")
    if running is None:
        return {
            **found,
            "standing": None,
            "update": None,
            "item": None,
            "plan": None,
            "state": None,
            "managed": None,
            "edit": None,
            "problems": None,
            "moving": (),
        }
    host = machine.name if machine is not None else resource.spec.get("host", "")
    item = next(
        (each for each in containers() if each.machine.name == host and each.running.name == running.name),
        None,
    )
    state = update_state(item) if item is not None else None
    standing = item.standing if item is not None else standing_of(running.image, host, running.name)
    # Its band's Update, as its row and its finding say it.
    update = update_said(item) if item is not None else standing.update_said
    plan = state.plan if state is not None else None
    # A move Renovate offers stands whether or not HQ can weigh it: an
    # update open, a pin merged it does not run yet, a branch it holds.
    if plan is None and state is not None and state.kind not in (UpdateKind.OPEN, UpdateKind.MERGED, UpdateKind.HELD):
        state = None
    return {
        **found,
        "standing": standing,
        "update": update,
        "item": item,
        "plan": plan,
        "state": state,
        # What opens the workflow that moves it, whether or not its row is above.
        "workflow": declared_link(OPEN, state.opens.url) if state is not None and state.workflow else None,
        # The repository whose Compose files build its image on its host.
        "managed": managed_by(item) if item is not None and item.standing.built_here else None,
        # Where the operator names what its image is built from, when the image does not say.
        "edit": offered_changes([resource])[resource.key].edit(resource.key, next=request.get_full_path()),
        "problems": _problems(item, request),
        # Each workflow instance whose work acts on it, from under way until its outcome was shown.
        "moving": acting_on(item.url) if item is not None else (),
    }


def _problems(item: Any, request: Any) -> dict[str, tuple[Any, ...]]:
    """The queue's rows about the container, each where its page draws it:
    a hardening one under Runtime and the rest its card holds under Source,
    each beside the notes of the checks no row there raises, and the others,
    its update's among them, above the page (``page``)."""

    url = request.path
    parts = {"page": About(urls=(url,))}
    if item is not None:
        parts = {CONTAINERS_CARD: About(urls=(url,), cards=(CONTAINERS_CARD,)), **parts}
    principal = web_principal(request.user)
    found = grouped(problems_by_part(parts, principal))
    card = [(rule_of(row["key"]), row) for row in found.get(CONTAINERS_CARD, ())]
    drawn = {rule for rule, _row in card}
    source = (
        *(row for rule, row in card if rule not in (HARDENING, UPDATE)),
        *(item.supply_chain.notes(principal, drawn) if item else ()),
    )
    runtime = (
        *(row for rule, row in card if rule == HARDENING),
        *(item.posture.notes(principal, drawn) if item else ()),
    )
    page = (*(row for rule, row in card if rule == UPDATE), *found.get("page", ()))
    return {"page": beside(page, (*source, *runtime)), "source": source, "runtime": runtime}


class ContainerListView(PageMixin, TemplateView):
    """Led by what to act on: a version with an update (``has_update``, as
    its row, its finding and every count judge it), or a vulnerable one the
    internet may reach (``needs_you``), each once however many containers run
    it. Then every container, one row each."""

    template_name = "control_plane/container_list.html"
    page_title = "Containers"
    page_reads = ("portainer.container",)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        found = containers()
        groups: dict[str, list] = {}
        for item in found:
            groups.setdefault(item.standing.label, []).append(item)
        # The images' reading is as old as its oldest image's.
        oldest = min(
            (item.standing for item in found if item.standing.read_at),
            key=lambda standing: standing.read_at,
            default=None,
        )
        # Each image to update offers the step its update stands on, as its
        # finding does, else says how the work HQ holds on it stands.
        back = self.request.get_full_path()
        update_now, no_update = [], []
        for running in groups.values():
            lead, standing = running[0], running[0].standing
            if standing.state != VULNERABLE and not has_update(lead):
                continue
            state = update_state(lead)
            group = {
                "standing": standing,
                "containers": running,
                "state": state,
                "plan": state.plan if state is not None else None,
            }
            if state is not None and has_update(lead):
                act, working = state.control(back), state.working
                # With no step to offer and no work under way, why it offers none.
                unoffered = "" if act or working else state.unoffered
                said = update_said(lead)
                update_now.append({**group, "said": said, "act": act, "working": working, "unoffered": unoffered})
            elif standing.state == VULNERABLE and needs_you(running):
                no_update.append(group)
        # Each reason is a section of its own, so its heading says what it holds.
        need_sections = [
            {
                "heading": heading,
                "lede": lede,
                "groups": listed,
                "table": need_table(heading, listed),
                "running": sum(len(group["containers"]) for group in listed),
            }
            for heading, lede, listed in (
                ("Update now", "", update_now),
                ("No update yet", "", no_update),
            )
            if listed
        ]
        context.update(
            containers=found,
            every=every_container(found),
            need_sections=need_sections,
            band=containers_band(
                tally(found), len({item.machine.name for item in found}), oldest.reading if oldest is not None else None
            ),
        )
        return context


class AppUpdatePressView(CommandPress):
    """The one press an app update's state offers (``update_state``), asked
    through the command its route ``submits``; its card says how it went."""

    answers = Answer.QUIET
    success_url_name = "control_plane:containers"

    @override
    def went_to(self, answer):
        """The page of the workflow it moves, where every step is watched, else where it was pressed."""

        return started(answer) or super().went_to(answer)
