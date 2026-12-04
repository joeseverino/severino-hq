"""Every running container, and whether what it runs is current and safe."""

from typing import Any, override

from django.shortcuts import redirect
from django.views import View
from django.views.generic import TemplateView

from hq.platform.application.pages import PageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next
from hq.platform.application.web_writes import run_posted
from hq.platform.core.web_refusals import refused
lazy from hq.platform.application.app_updates import UpdateKind, managed_by, plan_for, update_said, update_state
lazy from hq.platform.application.containers.findings import UPDATE, needs_you
lazy from hq.platform.application.containers.running import BEHIND, VULNERABLE, containers, standing_of
lazy from hq.platform.application.containers.standard import HARDENING
lazy from hq.platform.application.containers.tally import tally
lazy from hq.platform.application.findings.derived import rule_of
lazy from hq.platform.application.findings.model import CONTAINERS_CARD
lazy from hq.platform.application.machines import container_context
lazy from hq.platform.application.problems import About, grouped, problems_by_part
lazy from hq.platform.application.resource_capabilities import offered_changes
lazy from hq.platform.application.security import web_principal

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
            "act": None,
            "managed": None,
            "edit": None,
            "problems": None,
        }
    host = machine.name if machine is not None else resource.spec.get("host", "")
    item = next(
        (each for each in containers() if each.machine.name == host and each.running.name == running.name),
        None,
    )
    state = update_state(item) if item is not None else None
    standing = item.standing if item is not None else standing_of(running.image, host, running.name)
    # Its band's Update, as its row and its finding say it.
    update = update_said(item, state) if item is not None else standing.update_said
    plan = state.plan if state is not None else None
    # A move under way stands with no newer release listed: an update open, or a pin merged it does not run yet.
    if plan is None and state is not None and state.kind not in (UpdateKind.OPEN, UpdateKind.MERGED):
        state = None
    return {
        **found,
        "standing": standing,
        "update": update,
        "item": item,
        "plan": plan,
        "state": state,
        # The press beside its card's line.
        "act": state.control(request.get_full_path()) if state is not None else None,
        # The repository whose Compose files build its image on its host.
        "managed": managed_by(item) if item is not None and item.standing.built_here else None,
        # Where the operator names what its image is built from, when the image does not say.
        "edit": offered_changes([resource])[resource.key].edit(resource.key, next=request.get_full_path()),
        "problems": _problems(item, request),
    }


def _problems(item: Any, request: Any) -> dict[str, tuple[Any, ...]]:
    """The queue's rows about the container, each where its page draws it:
    a hardening one under Runtime and the rest its card holds under Source,
    each beside the notes of the checks no row there raises, and the others
    above the page (``page``). An update is the Upgrade section's to say."""

    url = request.path
    parts = {"page": About(urls=(url,))}
    if item is not None:
        parts = {CONTAINERS_CARD: About(urls=(url,), cards=(CONTAINERS_CARD,)), **parts}
    found = grouped(problems_by_part(parts, web_principal(request.user)))
    card = [(rule_of(row["key"]), row) for row in found.get(CONTAINERS_CARD, ())]
    drawn = {rule for rule, _row in card}
    return {
        "page": found.get("page", ()),
        "source": (
            *(row for rule, row in card if rule not in (HARDENING, UPDATE)),
            *(item.supply_chain.notes(drawn) if item else ()),
        ),
        "runtime": (*(row for rule, row in card if rule == HARDENING), *(item.posture.notes(drawn) if item else ())),
    }


class ContainerListView(PageMixin, TemplateView):
    """Led by what to act on (``needs_you``): a version with an upgrade worth
    making, or a vulnerable one the internet may reach, each once however many
    containers run it. Then every container, one row each."""

    template_name = "control_plane/container_list.html"
    page_title = "Containers"
    page_reads = ("portainer.container",)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        found = containers()
        groups: dict[str, dict] = {}
        for item in found:
            if item.standing.state in (VULNERABLE, BEHIND):
                groups.setdefault(
                    item.standing.label, {"standing": item.standing, "containers": [], "plan": plan_for(item)}
                )["containers"].append(item)
        # The images' reading is as old as its oldest image's.
        oldest = min(
            (item.standing for item in found if item.standing.read_at),
            key=lambda standing: standing.read_at,
            default=None,
        )
        needs = [group for group in groups.values() if needs_you(group["standing"], group["containers"])]
        # An image is listed to update when its plan recommends the move
        # (``Plan.recommended``). A vulnerable one with no such move is listed
        # only while the internet may reach it.
        update_now = [group for group in needs if group["plan"] is not None and group["plan"].recommended]
        no_update = [group for group in needs if group not in update_now]
        # Each image to update offers the press its update stands on, as its
        # finding does, else says how the work HQ holds on it stands.
        back = self.request.get_full_path()
        states = [update_state(group["containers"][0]) for group in update_now]
        update_now = [
            {**group, "act": state.control(back), "working": state.working}
            for group, state in zip(update_now, states, strict=True)
        ]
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
                (
                    "No update yet",
                    "Vulnerable images no release is known to fix, listed while the internet may reach them.",
                    no_update,
                ),
            )
            if listed
        ]
        context.update(
            containers=found,
            every=every_container(found),
            need_sections=need_sections,
            machines=len({item.machine.name for item in found}),
            tally=tally(found),
            reading=oldest.reading if oldest is not None else None,
        )
        return context


class AppUpdatePressView(View):
    """The one press an app update's state offers (``update_state``), asked
    through the command its route says the view ``runs``."""

    runs: tuple[str, ...] = ()

    def post(self, request, owner, name, **route):
        # Its card says how the press went, so a press that ran says nothing more.
        refused(request, run_posted(request, self.runs[0], {"repository": f"{owner}/{name}", **route}).answer)
        return redirect(safe_next(request, fallback=reverse("control_plane:containers")))
