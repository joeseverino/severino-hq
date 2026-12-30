"""A disabled section is gone from every surface at once, and comes back whole.

Every page left once all of them are disabled is crawled over the example
estate, which holds records of every section, and a link to a page that is not
there fails the crawl. Each switch is walked alone too: where records of the
sections still enabled may name one of it, on their pages and each page those
link to. What the API, MCP, search and Notifications are composed from is read
beside it, with what outlives the section: what the infrastructure raises, a
request held about it, and a calendar entry that names one of its records.
"""

from django.test import TestCase, tag
from django.urls import reverse
from django.utils import timezone

from hq.config.urls import SWITCHED
from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule
from hq.domains.control_plane.provider_adapters import CONNECTIONS
from hq.domains.control_plane.reading_due import ReadingDue
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.api.openapi import document
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog, SectionChoice

from .. import sweep_verdict, switched_on
from ..capabilities import capability_registry, command_spec, execute_capability
from ..dashboard import operating_snapshot
from ..domains import domain_navigation, host_domains
from ..findings.rules import finding_rules
from ..held_answer import request_url
from ..host_work import declare_readings
from ..integrations import held_graph
from ..notification_sources import INFRASTRUCTURE, raised
from ..references import reference_to
from ..resources import resource_registry
from ..section_choice import SWITCHES, SectionCommand, set_section
from ..security import Principal, cli_principal, operator_capabilities, web_principal
from ..web_writes import RETRY_KEY_FIELD
from .test_rendered import Crawl
from .writers import keyed

# For each switch, a change an agent asks of its records, and the model an entry of the calendar may name one of.
OF_EACH = {
    "Projects": ("project.create", {"name": "An asked project"}, Project),
    "Web": ("content.create", {"title": "An asked page"}, None),
    "Business": ("expense.create", {"date": "2026-07-25", "vendor": "Example Store", "item": "Cable"}, Asset),
}
# What the infrastructure is run from, whatever is disabled.
ALWAYS = {"hq.records", "hq.zones", "hq.connections", "hq.self", "hq.audit", "hq.agents"}


def composed() -> dict[str, set[str]]:
    """What each surface is made of now, by name."""

    return {
        "menu": {item.route for item in domain_navigation()},
        "commands": {spec.name for spec in capability_registry()},
        "resources": set(resource_registry()),
        "search": set(held_graph().search),
        "findings": {rule.name for rule in finding_rules()},
        "permissions": {str(each) for each in operator_capabilities()},
        "API": set(document()["paths"]),
    }


def through_connections() -> set[tuple[str, str]]:
    """What HQ asks each connection's credential for, and what the controller's next passes read."""

    asked = {(provider, name) for provider in CONNECTIONS for name in credential_permissions(provider, manages=True)}
    rows = set(ReadingDue.objects.values_list("kind", flat=True))
    return asked | {("read", kind) for kind in rows.intersection(sweep_verdict.clocks())}


def estate_findings() -> set[tuple[str, str, str]]:
    return {(each.rule, each.subject, each.part) for each in raised(INFRASTRUCTURE)}


def held(capability: str, payload: dict) -> ApprovalRequest:
    """An agent's ask of ``capability``, held for a person."""

    CapabilityRule.objects.create(subject="example-agent", capability=capability, rule="approve")
    agent = Principal("example-agent", "mcp", frozenset(command_spec(capability).required_capabilities))
    answer = execute_capability(capability, keyed(payload), principal=agent)
    return ApprovalRequest.objects.get(pk=answer["approval"]["id"])


@tag("walk")
class SectionsOffTests(Crawl, TestCase):
    maxDiff = None

    def setUp(self):
        self.addCleanup(switched_on.hold, switched_on.EVERY)

    def starts(self):
        return {path for path in super().starts() if self.every or _switched(path)}

    def follows(self, at, to):
        return self.every or _switched(at)

    def links_to_nothing_gone(self, *, every: bool) -> None:
        """``every`` page left links to no page that is gone, or each a section still enabled may be named on."""

        self.every = every
        refused: list[str] = []
        linked: dict[str, str] = {}
        for path, page in self.crawl(refused):
            linked |= dict.fromkeys(page.links, path)
        self.assertGreater(len(linked), 50)
        self.assertEqual({each: linked.get(each.partition(":")[0]) for each in refused}, {})

    def switch(self, group: str, *, on: bool) -> None:
        """Pressed on HQ's own page."""

        sent = {"section": group, "on": "1" if on else "0", RETRY_KEY_FIELD: f"example-{AuditLog.objects.count()}"}
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(reverse("hq_sections"), sent), reverse("hq_self"))

    def test_a_section_off_is_gone_everywhere_and_comes_back_whole(self):
        with throwaway_media(), seeds.built("standard") as owner:
            self.client.force_login(owner)
            whole, sections, records = composed(), {each.id for each in host_domains()}, Expense.objects.count()
            self.assertEqual(set(OF_EACH), {each.group for each in SWITCHES})
            findings, linked_name = estate_findings(), "A name only its record gives"
            declare_readings()
            connected = through_connections()
            for switch in SWITCHES:
                capability, payload, model = OF_EACH[switch.group]
                asked = held(capability, payload)
                about = str(reference_to(model.objects.first())) if model else ""
                entry = Entry.objects.create(
                    title="Example visit",
                    starts_on=timezone.localdate(),
                    about=about,
                    about_name=linked_name if model else "",
                )
                waits = f"{switch.group} is disabled. Enable it to approve this."
                with self.subTest(switch.group):
                    self.assertNotContains(self.client.get(request_url(asked.pk), follow=True), waits)
                    self.switch(switch.group, on=False)
                    gone = sections - {each.id for each in host_domains()}
                    self.assertEqual(len(gone), len(switch.sections))
                    left = composed()
                    for surface, names in whole.items():
                        (self.assertLessEqual if surface == "findings" else self.assertLess)(
                            left[surface], names, surface
                        )
                    serves = any(switch.group in kind.sections for kind in CONNECTIONS.values())
                    (self.assertLess if serves else self.assertEqual)(through_connections(), connected)
                    self.assertFalse(gone & (ALWAYS | {rule.domain for rule in finding_rules()}))
                    self.assertEqual(estate_findings(), findings)
                    self.assertContains(self.client.get(request_url(asked.pk), follow=True), waits)
                    self.assertContains(self.client.get(reverse("notifications")), str(asked.pk))
                    self.assertNotContains(self.client.get(entry.get_absolute_url()), linked_name)
                    cards = operating_snapshot(principal=web_principal(owner))["cards"]
                    self.assertEqual([card["id"] for card in cards if card["id"].startswith(tuple(gone))], [])
                    self.links_to_nothing_gone(every=False)

                    self.switch(switch.group, on=True)
                    self.assertEqual(composed(), whole)
                    self.assertEqual(through_connections(), connected)
            self.assertEqual(Expense.objects.count(), records)
            for switch in SWITCHES:
                self.switch(switch.group, on=False)
            self.links_to_nothing_gone(every=True)
            self.assertFalse(set(filter(_switched, self.starts())))
            said = AuditLog.objects.filter(object_type="Sections").count()
            self.assertEqual(said, 3 * len(SWITCHES))

    def test_a_new_install_has_none_of_them_until_one_is_switched_on(self):
        SectionChoice.objects.all().delete()
        switched_on.catch_up()
        self.assertEqual({each.id for each in host_domains() if each.label in _optional()}, set())
        # Its first boot asks for no reading of theirs, and enabling them has the next pass take each.
        declare_readings()
        before = set(sweep_verdict.clocks())
        for switch in SWITCHES:
            with self.captureOnCommitCallbacks(execute=True):
                set_section(SectionCommand(switch.group, on=True), principal=cli_principal())
        self.assertLess(before, set(sweep_verdict.clocks()))
        self.assertLessEqual(set(sweep_verdict.clocks()), set(ReadingDue.objects.values_list("kind", flat=True)))


def _switched(path: str) -> bool:
    """Whether ``path`` is a page of a section a switch disables."""

    return path.startswith(tuple(f"/{prefix}" for prefix in SWITCHED))


def _optional() -> set[str]:
    return {name for switch in SWITCHES for name in switch.sections}
