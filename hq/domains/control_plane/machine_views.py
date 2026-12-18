"""Machines and the tailnet: the list, one machine's page, and what a change to either would reach."""

from dataclasses import replace
from functools import cached_property
from typing import override

from django.urls import reverse_lazy
from django.views.generic import TemplateView

from hq.platform.application.containers.state import ContainerCount
from hq.platform.application.entity_links import entity_link
from hq.platform.application.glance import DASHBOARD_MACHINE, dashboard_machine_selected
from hq.platform.application.hq_self import LABEL as HQ_LABEL
from hq.platform.application.labels import Listed, lower_first
from hq.platform.application.machine_context import (
    band_counts,
    machine_links,
    problem_parts,
    sections_for as machine_sections,
    serves_links,
)
from hq.platform.application.machines import Machine, MachineState, in_states, machine, machine_catalog
from hq.platform.application.moments import moment
from hq.platform.application.pages import PageAction, PageDialog, PageMixin, RecordListMixin, RecordPageMixin
from hq.platform.application.resource_capabilities import (
    CREATE_CAPABILITY,
    MACHINE_DETAILS,
    declaration_actions,
    offered_changes,
    resource_capabilities,
)
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.service_context import RUNS_SECTION
from hq.platform.application.tables import Cell, DataTable, Row, TableColumn, quiet
from hq.platform.application.tailnet_context import TailnetContext, tailnet_context
from hq.platform.application.visit_refresh import page_visit
lazy from hq.platform.application import tailnet
lazy from hq.platform.application.automation_runs import HERE, RUN_HERE, PlaybookHere, playbooks_on
lazy from hq.platform.application.containers.tally import on_machine
lazy from hq.platform.application.docker_sections import docker_line
lazy from hq.platform.application.instances import moving
lazy from hq.platform.application.page_relations import for_machine
lazy from hq.platform.application.problems import beside, grouped, problems_by_part
lazy from hq.platform.application.record_ways import way_here
lazy from hq.platform.application.request.channel import forwarding_of
lazy from hq.platform.application.resource_operations import ACTION_CAPABILITY
lazy from hq.platform.application.tailnet import declaration, may_reach, ports, proposed_grant

from .cells import codes, run
from .container_tables import machine_containers
from .models import ManagedResource, OperationRequest
from .names import normalized_hostname
from .provider_adapters.declarations import MACHINE_KIND


class MachineListView(RecordListMixin, TemplateView):
    """Every machine anything reported, and what is on each.

    Nothing here is declared. A machine exists because a credential reaches it,
    a container runs on it, or a service is served from it, so adding a VPS is
    registering it somewhere rather than entering it here.
    """

    template_name = "control_plane/machine_list.html"
    page_title = "Machines"
    page_reads = ("tailscale.device", "portainer.environment")
    resource = "machines"
    context_object_name = "machines"
    fields = (
        "name",
        "url",
        "role",
        "roles",
        "state",
        "tone",
        "reached_by",
        "troubled",
        "containers.name",
        "running",
        "containers_visible",
        "hostnames",
        "presence.online",
        "presence.last_seen",
    )

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["table"] = DataTable(
            "Machines",
            MACHINE_COLUMNS,
            tuple(Row(_machine_cells(item)) for item in self.records),
            # What would fill it reads the database, so it is asked only of no machines.
            region={"empty": "No machines yet.", **({} if self.records else {"remedy": context["page"].remedy})},
        )
        context["machine_states"] = in_states(item["state"] for item in self.records)
        return context


MACHINE_COLUMNS = (
    TableColumn("Machine", kind="identifier"),
    TableColumn("Read through", kind="identifier", drop=3),
    TableColumn("Containers", drop=2),
    TableColumn("Serves", kind="identifier", drop=1),
    TableColumn("State", kind="status", css="key-col"),
)


def _machine_cells(item: dict) -> tuple[Cell, ...]:
    """A machine's row: its name and roles, the connections that read it, its
    containers, what it serves and its one state."""

    roles = Listed(*(Cell.chip(role["label"], role["detail"]) for role in item["roles"]), join="spaced")
    name = Cell.of(entity_link("machine", item["name"]))
    troubled = item["troubled"]
    if item["containers"]:
        containers = Cell(ContainerCount(item["running"], len(item["containers"])).said)
    else:
        containers = (
            Cell()
            if item["containers_visible"]
            else Cell("Not visible", muted=True, title="No connection reads containers.")
        )
    serves = Listed(*(Cell.of(entity_link("service", hostname)) for hostname in item["hostnames"]))
    presence = item.get("presence") or {}
    since = moment(presence.get("last_seen")) if presence and not presence.get("online") else None
    return (
        replace(name, parts=roles, lines=quiet(item["role"])),
        Cell(
            lines=tuple(
                replace(
                    Cell.of(entity_link("connection", ref)),
                    parts=Listed(
                        Cell(lower_first(troubled[ref]), muted=True) if ref in troubled else None, join="spaced"
                    ),
                )
                for ref in item["reached_by"]
            )
        ),
        containers,
        Cell(parts=serves, fit=True),
        replace(
            Cell.state(MachineState(item["state"])),
            lines=(Cell(moment=since, form="since", muted=True),) if since else (),
        ),
    )


def policy_edit(key: str) -> PageAction | None:
    """The tailnet policy's editor, when its declaration offers one."""

    resource = ManagedResource.objects.filter(key=key).first() if key else None
    return offered_changes([resource])[key].edit(key) if resource is not None else None


def _route_approval(device: ManagedResource | None) -> PageAction | None:
    """The press that approves the routes a machine advertises, through its
    tailnet device, where its kind takes it."""

    if (
        device is None
        or OperationRequest.Action.APPROVE_ROUTES not in resource_capabilities(device, running=()).actions
    ):
        return None
    return PageAction.command(ACTION_CAPABILITY[OperationRequest.Action.APPROVE_ROUTES], device.key)


# The policy test's dialog, which the tailnet page's head and a machine's page open.
POLICY_TEST = PageDialog(
    "whatif", "Policy test", "control_plane/_whatif_form.html", lede="Check whether the policy allows a connection."
)


# The rules that decided a policy test, each by its line, whom it admits and to what.
MATCHING_RULES = (
    TableColumn("Rule", kind="status", cell=lambda rule: Cell(f"line {rule['line']}" if rule.get("line") else "")),
    TableColumn("Admits", kind="identifier", cell=lambda rule: codes(rule.get("who") or ())),
    TableColumn("To", kind="identifier", cell=lambda rule: codes(rule.get("to") or ())),
)
# The grant that would allow what a policy test was refused.
GRANT_NEEDED = (
    TableColumn("From", kind="identifier", cell=lambda grant: codes(grant["src"])),
    TableColumn("To", kind="identifier", cell=lambda grant: codes(grant["dst"])),
    TableColumn("Ports", kind="identifier", cell=lambda grant: codes(grant["ip"])),
)


def whatif_context(request, default: str = "", *, target_default: str | None = None) -> dict:
    """Everything the reachability panel needs, wherever it is included.

    One function because the panel appears on more than one page and the two
    must not drift into disagreeing about what they were asked. ``default``
    is the device a page is already about, so opening the panel there starts
    with the question most likely being asked.
    """

    known = tailnet.devices()
    asked = {
        "source": request.GET.get("source", "") or default,
        "target": request.GET.get("target", "") or (default if target_default is None else target_default),
        "port": request.GET.get("port", ""),
    }
    context = {
        "device_names": sorted(known),
        "ports": ports(),
        "asked": asked,
        "whatif_action": request.path,
        "policy_test": POLICY_TEST,
        "policy_edit": policy_edit(declaration()),
    }
    # Answered only when all three were given. A half-filled form is a question
    # nobody has asked yet, not one whose answer is "no".
    if asked["source"] and asked["target"] and asked["port"].isdigit():
        verdict = may_reach(asked["source"], asked["target"], int(asked["port"]))
        context["verdict"] = verdict
        context["rules"] = DataTable.of("Matching rules", MATCHING_RULES, verdict.rules)
        # A refusal is the moment somebody wants to change the policy, so the
        # grant that would allow it is worked out here rather than left as an
        # exercise. Shown, never applied: what to do about a denial is the
        # operator's call and the editor is where it is made.
        if verdict.known and not verdict.allowed:
            proposal = context["proposal"] = proposed_grant(asked["source"], asked["target"], int(asked["port"]))
            context["grant"] = DataTable.of("Grant needed", GRANT_NEEDED, (proposal,) if proposal else ())
    return context


class TailnetView(PageMixin, TemplateView):
    """The tailnet, and whether one machine may reach another.

    A page because the question has nowhere else to live. Reachability is not a
    property of any one declaration: it is the policy's answer about a pair,
    so it belongs beside the devices rather than on any of them.
    """

    template_name = "control_plane/tailnet.html"
    page_title = "Tailnet"
    page_reads = ("tailscale.policy", "tailscale.device")

    @override
    def get_page_actions(self):
        edit = policy_edit(self.tailnet.declaration)
        return (
            PageAction(
                "Policy test",
                reverse("control_plane:tailnet"),
                primary=True,
                modal=POLICY_TEST,
            ),
            *((edit,) if edit else ()),
            PageAction("All machines", reverse("control_plane:machines")),
        )

    @override
    def get(self, request, *args, **kwargs):
        self.tailnet = tailnet_context(principal=web_principal(request.user))
        return super().get(request, *args, **kwargs)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(whatif_context(self.request))
        context["tailnet"] = self.tailnet
        context["tables"] = tailnet_tables(self.tailnet)
        return context


def tailnet_tables(found: TailnetContext) -> dict[str, DataTable]:
    """The tailnet page's tables: its grants, its groups and tags, its
    services, its shell rules and its app connectors."""

    policy = found.policy
    return {
        "grants": DataTable(
            "Grants",
            (TableColumn("From"), TableColumn("To"), TableColumn("Ports", kind="identifier", drop=1)),
            tuple(Row((_names(each.sources), _names(each.destinations), _ports(each.rule))) for each in found.grants),
        ),
        "groups": DataTable(
            "Groups and tags",
            (
                TableColumn("Name", kind="identifier"),
                TableColumn("Members", kind="identifier"),
                TableColumn("Devices", drop=1),
            ),
            (
                *(
                    Row(
                        (Cell(group.get("name", ""), readout=True), Cell(", ".join(group.get("members") or ())), Cell())
                    )
                    for group in policy.groups
                ),
                *(
                    Row(
                        (
                            Cell(row.tag.get("name", ""), readout=True),
                            Cell(
                                "owned by",
                                muted=True,
                                parts=Listed(Cell(", ".join(row.tag.get("owners") or ())), join="spaced"),
                            ),
                            run(Cell.of(link) for link in row.devices)
                            if row.devices or not row.unworn
                            else Cell("no device has this tag", muted=True),
                        )
                    )
                    for row in found.tags
                ),
            ),
        ),
        "services": DataTable.of(
            "Tailnet services",
            (
                TableColumn(
                    "Service", kind="identifier", cell=lambda service: Cell(service.get("name", ""), readout=True)
                ),
                TableColumn(
                    "Answers at", kind="identifier", cell=lambda service: codes(service.get("addresses") or ())
                ),
                TableColumn(
                    "Ports", kind="identifier", drop=2, cell=lambda service: Cell(" ".join(service.get("ports") or ()))
                ),
                TableColumn("Note", drop=1, cell=lambda service: Cell(service.get("comment", ""), muted=True)),
            ),
            policy.services,
        ),
        "ssh": DataTable(
            "Shell access",
            (
                TableColumn("From"),
                TableColumn("To"),
                TableColumn("As", kind="identifier", drop=2),
                TableColumn("Re-authenticate", kind="status", drop=1),
            ),
            tuple(
                Row(
                    (
                        _names(each.sources),
                        _names(each.destinations),
                        codes(each.rule.get("users") or ()),
                        _checks(each.rule),
                    )
                )
                for each in found.ssh_rules
            ),
        ),
        "connectors": DataTable.of(
            "App connectors",
            (
                TableColumn(
                    "Name", kind="identifier", cell=lambda connector: Cell(connector.get("name", ""), readout=True)
                ),
                TableColumn(
                    "Routed by", kind="identifier", cell=lambda connector: codes(connector.get("connectors") or ())
                ),
                TableColumn(
                    "For",
                    kind="identifier",
                    cell=lambda connector: run(
                        replace(Cell.of(entity_link("service", domain)), readout=True)
                        for domain in connector.get("domains") or ()
                    ),
                ),
            ),
            policy.app_connectors,
        ),
    }


def _names(names) -> Cell:
    """Names a tailnet policy writes, each that stands for a machine its link."""

    return run(
        replace(Cell.of(name.link), readout=True) if name.link else Cell(name.text, readout=True) for name in names
    )


def _ports(rule: dict) -> Cell:
    """A grant's ports, each followed by its name where it has one."""

    return run(
        part
        for ip, name in rule.get("ports") or ()
        for part in (Cell(ip, readout=True), *((Cell(name),) if name else ()))
    )


def _checks(rule: dict) -> Cell:
    """Whether a shell rule asks its person to sign in again before the shell opens."""

    action = rule.get("action", "")
    return Cell("Yes") if action == "check" else Cell("No", name=True) if action == "accept" else Cell(action)


class MachineDetailView(RecordPageMixin, TemplateView):
    """One machine, and everything that ties to it.

    A container's host, a proxy's forwarding address, what a Portainer says it
    reaches and which credential opens a shell there are four facts about one
    thing, and this is the page where they meet.
    """

    template_name = "control_plane/machine_detail.html"
    resource = "machines"
    context_object_name = "machine"
    page_trail = (("Machines", reverse_lazy("control_plane:machines")),)

    @cached_property
    def found(self) -> Machine:
        """The machine as the catalog holds it, which the records of other
        kinds about it are asked by."""

        found = machine(self.record["name"])
        assert found is not None  # noqa: S101 - its record was just read from the same catalog
        return found

    @override
    def get_page_actions(self):
        record = self.record
        if record["declaration"]:
            # The machine's declaration is edited from its own page.
            actions: list[PageAction | None] = [*declaration_actions(self.declarations.get(record["declaration"]))]
            # Whether the dashboard's header shows its telemetry, said by where it stands.
            shown = dashboard_machine_selected(record["declaration"])
            actions.append(
                PageAction.command(DASHBOARD_MACHINE, record["declaration"], variant="off" if shown else "on")
            )
        else:
            # Seeded with the name and addresses HQ knows, and back here after
            # saving. A machine the tailnet device declaration already names
            # gets its details added; one with no declaration at all is declared.
            seed = {"name": record["name"], "addresses": record["addresses"]}
            actions = [
                PageAction.command(
                    CREATE_CAPABILITY,
                    variant=MACHINE_DETAILS if record["tailnet_device"] else MACHINE_KIND,
                    query={"kind": MACHINE_KIND, **seed, "next": record["url"]},
                ),
            ]
        return (*self._run_here(), *actions)

    @cached_property
    def declarations(self) -> dict[str, ManagedResource]:
        """The machine's own declaration and its tailnet device's, read together, by key."""

        keys = [key for key in (self.record["declaration"], self.record["tailnet_device"]) if key]
        return ManagedResource.objects.in_bulk(keys, field_name="key") if keys else {}

    @cached_property
    def playbooks_here(self) -> tuple[PlaybookHere, ...]:
        """Each playbook its reader may run on this machine."""

        return playbooks_on(normalized_hostname(self.record["name"]), web_principal(self.request.user))

    def _run_here(self) -> tuple[PageAction, ...]:
        """One playbook's Run page with this machine chosen, or a dialog of several, Playbooks without script."""

        if not self.playbooks_here:
            return ()
        if len(self.playbooks_here) == 1:
            here, hosts = self.playbooks_here[0], (normalized_hostname(self.record["name"]),)
            only = PageAction.command(here.capability, variant=HERE, query={"hosts": hosts})
            return (only,) if only is not None else ()
        dialog = PageDialog("run-playbook", RUN_HERE, "control_plane/_run_playbook.html")
        return (PageAction(RUN_HERE, reverse("control_plane:playbooks"), modal=dialog),)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        record, found = self.record, self.found
        context["approve_routes"] = _route_approval(self.declarations.get(record["tailnet_device"]))
        # What else HQ can say about this machine, from a registry rather than
        # from this view. A band appears because a resolver produced one, so
        # what HQ learns next reaches the page without either being edited.
        principal = web_principal(self.request.user)
        sections = machine_sections(found, principal=principal)
        whole, context["relationships"] = for_machine(found, sections, principal=principal)
        context["serves_links"] = serves_links(found, whole)
        # One Docker environment is a line under the containers heading. Its
        # table is left for a machine that has several.
        context["docker"] = docker_line(found) if found.containers else None
        # Its runs are drawn under its load, where an operator looks first.
        context["runs"] = tuple(section for section in sections if section.id == RUNS_SECTION)
        context["sections"] = tuple(
            section
            for section in sections
            if section.id != RUNS_SECTION and not (context["docker"] and section.id == "docker-environment")
        )
        context["playbooks_here"] = self.playbooks_here
        # A playbook a run is in the way of, as every refused press stands: its reason in its own panel.
        context["playbook_entries"] = tuple(
            (here, PageAction(here.title, "", refusal=here.in_way.sentence) if here.in_way else None)
            for here in self.playbooks_here
        )
        # How many names the page's own table lists, which the band then counts.
        context["names_listed"] = next(
            (len(section.records) for section in context["sections"] if section.id == "names"), 0
        )
        context.update(machine_links(record))
        context.update(band_counts(found, context["serves_links"], context["reached_links"]))
        # Whether you are reading this on the machine it describes: HQ already
        # judged the caller's address for the network gate, and the record
        # carries every address the machine answers at.
        context["is_this_device"] = forwarding_of(self.request).reported in record["addresses"]
        context["hq_label"] = HQ_LABEL
        context["state"] = MachineState(record["state"])
        context["page_aside"] = "control_plane/_machine_status.html"
        context["page_visit"] = page_visit("machine", record["name"])

        # Whether what each container runs is current and safe, as the
        # containers page says it, and what the machine keeps that nothing runs.
        context.update(held := on_machine(found))
        context["shown_table"] = machine_containers("Shown containers", held["shown_containers"], held["items"])
        context["folded_table"] = machine_containers("Hidden containers", held["folded_containers"], held["items"])
        # Each line under the part it is about, as HQ's own page draws them.
        by_part = grouped(problems_by_part(problem_parts(record), principal))
        cards = [row for part, rows in by_part.items() if part != "page" for row in rows]
        # Its own rows, with the row of each workflow instance whose work acts on it (``instances.moving``).
        page = way_here(
            self.request.path,
            principal,
            problems=beside(by_part.get("page", ()), cards),
            moving=moving(normalized_hostname(record["name"])),
        )
        context["problems_in"] = {**by_part, "page": page.problems}
        # The rows the head's Refresh reads again (action_tags.page_refresh), every part's.
        context["problems"] = (*page.problems, *cards)
        # The same panel as the tailnet page, started on this machine. Asked
        # here it is nearly always about this one, so both ends default to it
        # and changing either is one dropdown rather than three.
        # From this device to the machine HQ runs on, which is the question a
        # machine page is usually asked. On HQ's own machine the target is left
        # for the operator to choose.
        own = record["presence"]["tailnet_name"] if record["presence"] else ""
        hq = next((item for item in machine_catalog() if item.runs_hq), None)
        hq_device = hq.presence.tailnet_name if hq and hq.presence else ""
        context.update(
            whatif_context(
                self.request,
                default=own,
                target_default="" if hq_device == own else hq_device,
            )
        )
        return context
