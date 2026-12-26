"""Machines and the tailnet: the list, one machine's page, and what a change to either would reach."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from functools import cached_property
from operator import itemgetter
from typing import TYPE_CHECKING, Any, override

from django.utils.text import get_text_list
from django.views.generic import TemplateView

from hq.platform.application.action_links import Press
from hq.platform.application.containers.state import ContainerCount, ContainerState
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import entity_link
from hq.platform.application.front_doors import front_doors
from hq.platform.application.glance import DASHBOARD_MACHINE, dashboard_machine_selected
from hq.platform.application.hq_self import own_machine
from hq.platform.application.labels import Listed, lower_first, say
from hq.platform.application.linked import Linked
from hq.platform.application.machine_context import (
    latest_runs,
    problem_parts,
    recorded_as,
    sections_for as machine_sections,
    serves_links,
)
from hq.platform.application.machine_facts import machine_band, peering_facts, tailnet_facts
from hq.platform.application.machines import Machine, MachineState, in_states, machine
from hq.platform.application.moments import moment
from hq.platform.application.page_body import Band, Empty, Section
from hq.platform.application.pages import PageAction, PageDialog, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.projection import projected
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordListMixin, RecordPageMixin
from hq.platform.application.resource_capabilities import (
    CREATE_CAPABILITY,
    MACHINE_DETAILS,
    declaration_actions,
    offered_changes,
    resource_capabilities,
)
from hq.platform.application.routes import reverse
from hq.platform.application.security import Principal, web_principal
from hq.platform.application.service_context import RUNS_SECTION
from hq.platform.application.site_publish import LOAD, last_served
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Piece, Row, Said, codes, links, quiet
from hq.platform.application.tailnet_context import TailnetContext, tailnet_context
from hq.platform.application.ui import ended
from hq.platform.application.url_query import with_query
lazy from hq.platform.application import tailnet
lazy from hq.platform.application.automation_runs import HERE, RUN_HERE, PlaybookHere, playbooks_on
lazy from hq.platform.application.containers.tally import on_machine
lazy from hq.platform.application.docker_sections import docker_line
lazy from hq.platform.application.findings.model import CONTAINERS_CARD, TAILNET_CARD
lazy from hq.platform.application.instances import moving
lazy from hq.platform.application.page_relations import for_machine, relations
lazy from hq.platform.application.policy_links import names_said
lazy from hq.platform.application.problems import beside, grouped, problems_by_part
lazy from hq.platform.application.record_ways import way_here
lazy from hq.platform.application.references import referenced_by
lazy from hq.platform.application.related import related
lazy from hq.platform.application.request.channel import forwarding_of
lazy from hq.platform.application.tailnet import declaration, may_reach, ports, proposed_grant
lazy from hq.platform.application.tailnet_device_findings import approval_of
lazy from hq.platform.application.tone import Phrase, Tone

from .container_tables import last_reads, machine_containers
from .models import ManagedResource, OperationRequest
from .names import normalized_hostname
from .provider_adapters.declarations import MACHINE_KIND

if TYPE_CHECKING:
    from hq.platform.application.answers.machine import MachineRecord


class MachineListView(RecordListMixin, TemplateView):
    """Every machine anything reported, and what is on each.

    Nothing here is declared. A machine exists because a credential reaches it,
    a container runs on it, or a service is served from it, so adding a VPS is
    registering it somewhere rather than entering it here.
    """

    page_title = "Machines"
    page_reads = ("tailscale.device", "portainer.environment", "machine")
    resource = "machines"
    fields = (
        "name",
        "url",
        "role",
        "roles",
        "state",
        "tone",
        "reached_by",
        "troubled",
        "containers.state",
        "containers_visible",
        "hostnames",
        "presence.online",
        "presence.last_seen",
    )

    @override
    def body(self):
        return (
            Cell(in_states(item["state"] for item in self.records), muted=True),
            DataTable(
                "Machines",
                MACHINE_COLUMNS,
                tuple(Row(_machine_cells(item)) for item in self.records),
                region={"empty": "No machines yet."},
            ),
        )


MACHINE_COLUMNS = (
    Field("Machine", kind="identifier"),
    Field("Read through", kind="identifier", drop=3),
    Field("Containers", drop=2, tools=("portainer",)),
    Field("Serves", kind="identifier", drop=1),
    Field("State", kind="status", css="key-col"),
)


def _machine_cells(item: Mapping[str, Any]) -> tuple[Cell, ...]:
    """A machine's row: its name and roles, the connections that read it, its
    containers, what it serves and its one state."""

    roles = Listed(*(Cell.chip(role["label"], role["detail"]) for role in item["roles"]), join="spaced")
    name = Cell.of(entity_link("machine", item["name"]))
    troubled = item["troubled"]
    counted_here = ContainerCount.of(ContainerState(each["state"]) for each in item["containers"])
    containers = Cell(counted_here.said) if item["containers"] else Cell()
    serves = Listed(*(Cell.of(entity_link("service", hostname)) for hostname in item["hostnames"]))
    presence = item.get("presence") or {}
    since = moment(presence.get("last_seen")) if presence and presence.get("online") is False else None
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


@projected
def policy_edit(key: str) -> PageAction | None:
    """The tailnet policy's editor, when its declaration offers one."""

    resource = ManagedResource.objects.filter(key=key).first() if key else None
    return offered_changes([resource])[key].edit(key) if resource is not None else None


def _route_approval(device: ManagedResource | None, routes: Iterable[str]) -> PageAction | None:
    """The press that approves ``routes``, those the page shows waiting,
    through the machine's tailnet device, where its kind takes it."""

    if (
        device is None
        or OperationRequest.Action.APPROVE_ROUTES not in resource_capabilities(device, running=()).actions
    ):
        return None
    return PageAction.of(approval_of(device.key, routes))


# The rules that decided a policy test, each by its line, whom it admits and to what.
MATCHING_RULES = (
    Field("Rule", kind="status", value=lambda rule: Cell(f"line {rule.line}" if rule.line else "")),
    Field("Admits", kind="identifier", value=lambda rule: codes(rule.who)),
    Field("To", kind="identifier", value=lambda rule: codes(rule.to)),
)
# The grant that would allow what a policy test was refused.
GRANT_NEEDED = (
    Field("From", kind="identifier", value=lambda grant: codes(grant["src"])),
    Field("To", kind="identifier", value=lambda grant: codes(grant["dst"])),
    Field("Ports", kind="identifier", value=lambda grant: codes(grant["ip"])),
)


def policy_test(request, default: str = "", *, target_default: str | None = None) -> dict[str, Any]:
    """The policy test's choices, and its answer once it is asked whole.

    ``default`` is the device a page is already about, by its key, so opening the dialog
    there starts with the question most likely being asked.
    """

    asked = {
        "source": request.GET.get("source", "") or default,
        "target": request.GET.get("target", "") or (default if target_default is None else target_default),
        "port": request.GET.get("port", ""),
    }
    context: dict[str, Any] = {
        "devices": sorted(((key, found.label) for key, found in tailnet.devices().items()), key=itemgetter(1)),
        "ports": ports(),
        "asked": asked,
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


def policy_dialog(test: Mapping[str, Any]) -> PageDialog:
    """The policy test's dialog, which the tailnet page's head and a machine's page open."""

    title, lede = "Policy test", "Check whether the policy allows a connection."
    return PageDialog("whatif", title, (Piece(Partial.POLICY_TEST, test, words=title),), lede)


class TailnetView(PageMixin, TemplateView):
    """The tailnet, and whether one machine may reach another.

    A page because the question has nowhere else to live. Reachability is not a
    property of any one declaration: it is the policy's answer about a pair,
    so it belongs beside the devices rather than on any of them.
    """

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
                modal=policy_dialog(policy_test(self.request)),
            ),
            *((edit,) if edit else ()),
            PageAction("All machines", reverse("control_plane:machines")),
        )

    @cached_property
    def tailnet(self) -> TailnetContext:
        return tailnet_context(principal=web_principal(self.request.user))

    def _answer(self) -> Piece:
        """The policy test's answer, asked for by itself."""

        return Piece(Partial.POLICY_ANSWER, policy_test(self.request), words="")

    regions = frozendict({"whatif": _answer})

    @override
    def body(self):
        found = self.tailnet
        unread = found.unreadable
        return (
            *(
                (
                    Section("Tailnet policy", Band(found.band)),
                    Section("Settings", found.setting_facts),
                    *(Section(heading, table) for heading, table in tailnet_tables(found).items()),
                )
                if found.known
                else (Empty("Tailnet policy not read yet."),)
            ),
            Cell.saying(
                Listed(
                    ended(f"Could not be read: {get_text_list(list(unread), 'and')}"),
                    Linked("Connections", reverse("control_plane:connections")),
                    join="spaced",
                )
            )
            if unread
            else None,
        )


def tailnet_tables(found: TailnetContext) -> dict[str, DataTable]:
    """The tailnet page's tables by heading: its grants, its groups and tags,
    its services, its shell rules, which are apart from the grants under a key
    of their own in the policy, and its app connectors."""

    policy = found.policy
    return {
        "Grants": DataTable(
            "Grants",
            (Field("From"), Field("To", css="key-col"), Field("Ports", kind="identifier", css="key-col")),
            tuple(
                Row((names_said(each.sources), names_said(each.destinations), _ports(each.ports)))
                for each in found.grants
            ),
            region={"empty": "No grants."},
        ),
        "Groups and tags": DataTable(
            "Groups and tags",
            (
                Field("Name", kind="identifier"),
                Field("Members", kind="identifier"),
                Field("Devices", css="key-col"),
            ),
            (
                *(Row((Cell(group.name, readout=True), codes(group.members), Cell())) for group in policy.groups),
                *(
                    Row(
                        (
                            Cell(row.tag.name, readout=True),
                            Cell("Owned by", muted=True, parts=codes(row.tag.owners).parts),
                            links(row.devices)
                            if row.devices or not row.unworn
                            else Cell("No device has this tag", muted=True),
                        )
                    )
                    for row in found.tags
                ),
            ),
        ),
        "Services": DataTable.of(
            "Tailnet services",
            (
                Field("Service", kind="identifier", value=lambda service: Cell(service.name, readout=True)),
                Field("Answers at", kind="identifier", value=lambda service: codes(service.addresses)),
                Field("Ports", kind="identifier", drop=2, value=lambda service: codes(service.ports)),
                Field("Note", drop=1, value=lambda service: Cell(service.comment, muted=True)),
            ),
            policy.services,
        ),
        "Shell access": DataTable(
            "Shell access",
            (
                Field("From"),
                Field("To"),
                Field("As", kind="identifier", drop=2),
                Field("Re-authenticate", kind="status", drop=1),
            ),
            tuple(
                Row(
                    (
                        names_said(each.sources),
                        names_said(each.destinations),
                        codes(each.rule.users),
                        _checks(each.rule.action),
                    )
                )
                for each in found.ssh_rules
            ),
        ),
        "App connectors": DataTable.of(
            "App connectors",
            (
                Field("Name", kind="identifier", value=lambda connector: Cell(connector.name, readout=True)),
                Field("Routed by", kind="identifier", value=lambda connector: codes(connector.connectors)),
                Field(
                    "For",
                    kind="identifier",
                    value=lambda connector: codes(entity_link("service", domain) for domain in connector.domains),
                ),
            ),
            policy.app_connectors,
        ),
    }


def _ports(ports: tuple[tuple[str, str], ...]) -> Cell:
    """A grant's ports, each before its name where it has one."""

    return Cell(parts=Listed(*(Cell(Code(ip), readout=True, after=f" {name}" if name else "") for ip, name in ports)))


def _checks(action: str) -> Cell:
    """Whether a shell rule asks its person to sign in again before the shell opens."""

    return Cell("Yes") if action == "check" else Cell("No", name=True) if action == "accept" else Cell(action)


class MachineDetailView(RecordPageMixin, TemplateView):
    """One machine, and everything that ties to it.

    A container's host, a proxy's forwarding address, what a Portainer says it
    reaches and which credential opens a shell there are four facts about one
    thing, and this is the page where they meet.
    """

    resource = "machines"
    visits = "machine"
    record: MachineRecord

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
                PageAction.of(Press(DASHBOARD_MACHINE, record["declaration"], variant="off" if shown else "on"))
            )
        else:
            # Seeded with the name and addresses HQ knows, and back here after
            # saving. A machine the tailnet device declaration already names
            # gets its details added; one with no declaration at all is declared.
            seed: dict[str, str | tuple[str, ...]] = {"name": record["name"], "addresses": tuple(record["addresses"])}
            actions = [
                PageAction.of(
                    Press(
                        CREATE_CAPABILITY,
                        given={"kind": MACHINE_KIND, **seed, "next": record["url"]},
                        variant=MACHINE_DETAILS if record["tailnet_device"] else MACHINE_KIND,
                    )
                ),
            ]
        if (door := front_doors().get(normalized_hostname(record["name"]))) is not None and not last_served(
            door.server
        ):
            actions.append(PageAction.of(Press(LOAD, {"server": door.server})))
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
            only = PageAction.of(Press(here.capability, given={"hosts": hosts}, variant=HERE))
            return (only,) if only is not None else ()
        listed = Piece(Partial.RUN_PLAYBOOK, {"playbooks": self.playbooks_here}, words=RUN_HERE)
        dialog = PageDialog("run-playbook", RUN_HERE, (listed,))
        return (PageAction(RUN_HERE, reverse("control_plane:playbooks"), modal=dialog),)

    @cached_property
    def principal(self) -> Principal:
        return web_principal(self.request.user)

    @cached_property
    def by_part(self) -> Mapping[str, tuple[Any, ...]]:
        """What is open about the machine, by the part of its page each is about."""

        return grouped(problems_by_part(problem_parts(self.record), self.principal))

    @override
    def problems(self):
        """Its own rows, with the row of each workflow instance whose work acts on it (``instances.moving``)."""

        cards = [row for part, rows in self.by_part.items() if part != "page" for row in rows]
        return way_here(
            self.request.path,
            self.principal,
            problems=beside(self.by_part.get("page", ()), cards),
            moving=moving(normalized_hostname(self.record["name"])),
        ).problems

    @override
    def status(self):
        """Its state as the list says it (each connection's own answer is under
        "Read through"), then where it answers and what else it is called."""

        record, presence = self.record, self.record["presence"]
        last = presence["last_seen"] if presence and presence["online"] is False else None
        unread = say(t"no connection reads it{'' if record['declaration'] else Phrase('; another record names it')}")
        shown = record["header_addresses"]
        return (
            replace(Cell.state(MachineState(record["state"])), parts=_since(last)),
            # HQ judged the caller's address for the network gate, and the record carries every one the machine answers at.
            Cell.toned("This device", Tone.GOOD, title="You are viewing this page from this machine")
            if forwarding_of(self.request).reported in record["addresses"]
            else None,
            record["role"],
            None if record["reached_by"] else unread,
            None if shown else Cell(record["address"], readout=True),
            *(
                Listed(
                    Cell(at["label"], muted=True),
                    Cell(at["address"], readout=True),
                    Quoted(at["holder"]),
                    join="spaced",
                )
                for at in shown
            ),
            Listed("also known as", codes(record["aliases"]), join="spaced") if record["aliases"] else None,
        )

    def _runs(self) -> Section | None:
        return latest_runs(self.record["name"], principal=self.principal)

    regions = frozendict({RUNS_SECTION: _runs})

    @override
    def body(self):
        """How it is doing and what was last done to it, before what it holds,
        how it stands on the tailnet and what names it."""

        record, found, load = self.record, self.found, self.record["load"]
        sections = machine_sections(found, principal=self.principal)
        whole, relationships = for_machine(found, sections, principal=self.principal)
        docker = docker_line(found) if found.containers else None
        listed = next((len(section.counts or ()) for section in sections if section.id == "names"), 0)
        held = on_machine(found)
        band = machine_band(found, record, serves_links(found, whole), listed, held["container_counts"])
        peering = record["presence"]["peering"] if record["presence"] else None
        return (
            Section("Summary", Band(band)),
            Section(
                "Current load",
                Band(tuple(Fact(each["label"], each["value"], each["detail"]) for each in load["metrics"])),
                aside=Cell.reading(at=moment(load["observed_at"])),
            )
            if load
            else None,
            self.region(RUNS_SECTION),
            self._containers(held, docker),
            # One Docker environment is the line beside the containers; its table is for several.
            *(section for section in sections if not (docker and section.id == "docker-environment")),
            self._tailnet(),
            Section("Peered with HQ", peering_facts(peering)) if peering else None,
            recorded_as(found, principal=self.principal),
            *related(*referenced_by("machine", record["name"], principal=self.principal)),
            *relations(relationships),
        )

    def _containers(self, held: Mapping[str, Any], docker: Listed[Said] | None) -> Section | None:
        """Each container, whether what it runs is current and safe, the hidden
        ones folded: HQ can act on one, so it is never left out."""

        if not self.record["containers"]:
            return None
        shown, folded = (
            machine_containers(f"{word} containers", held[f"{part}_containers"], held["items"])
            for word, part in (("Shown", "shown"), ("Hidden", "folded"))
        )
        return Section(
            "Containers",
            (shown, Section("Hidden", folded, folded=True)),
            aside=Listed(
                docker, *(age for _through, age in last_reads(each.running for each in held["items"].values()))
            ),
            problems=self.by_part.get(CONTAINERS_CARD, ()),
        )

    def _tailnet(self) -> Section | None:
        """How it stands on the tailnet, and the policy test asked of it."""

        if self.record["presence"] is None:
            return None
        approve = _route_approval(
            self.declarations.get(self.record["tailnet_device"]), self.record["presence"]["unapproved_routes"]
        )
        asked = self.policy["asked"]
        ends = {"source": asked["source"], "target": asked["target"]}
        dialog = policy_dialog(self.policy)
        test = PageAction(dialog.title, with_query(reverse("control_plane:tailnet"), ends), modal=dialog)
        return Section(
            "Tailnet",
            tailnet_facts(self.record, approve),
            presses=(test,) if self.policy["devices"] else (),
            problems=self.by_part.get(TAILNET_CARD, ()),
        )

    @cached_property
    def policy(self) -> dict[str, Any]:
        """The policy test as the tailnet page asks it, from this machine to
        HQ's, the question its page is usually asked; on HQ's own the operator names the target."""

        presence = self.record["presence"]
        own = presence["node_id"] if presence else ""
        hq = own_machine()
        hq_device = hq.presence.key if hq and hq.presence else ""
        return policy_test(self.request, default=own, target_default="" if hq_device == own else hq_device)


def _since(last: Any) -> Listed[Cell]:
    return Listed(Cell(moment=moment(last), form="since") if last else None, join="spaced")
