"""Machines, and where each one's facts come from.

Observation first: a machine is here because something reported it (a
credential that reaches it, a container running on it, a service served from it)
so adding a VPS is registering it somewhere rather than entering it here.

A declaration is the other half, for what nothing can sweep: a printer, an
offline CA, a phone. It carries what the machine is for and the addresses that
reach it, and it puts the machine on the board by itself.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.analytics.models import AnalyticsSite, RumDaily
from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
from hq.platform.application.inventory_testing import store
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import connection, declare, managing_everything, operator

from ..absence import DoesNotApply
from ..capabilities import capability_words
from ..connections.reach import connection_reach
from ..facts import Subject
from ..hq_self import hq_service
from ..machine_context import reached_through, sections_for
from ..machine_roles import role_context, roles_of
from ..machines import machine
from ..policy_links import PolicyNames
from ..resource_capabilities import UPDATE_CAPABILITY
from ..security import Capability, Principal
from ..services import CONTAINER_KIND
from ..url_query import with_query


class MachinePageTests(TestCase):
    def setUp(self):
        operator(self.client)
        connection(
            "portainer",
            "a-portainer",
            endpoint="https://portainer.example",
            reaches=["a-docker-host"],
        )
        store(
            CONTAINER_KIND,
            {
                "name": "app",
                "host": "a-docker-host",
                "image": "nginx:alpine",
                "state": "running",
                "ports": [8081],
            },
        )

    def test_the_page_never_carries_a_credential(self):
        response = self.client.get(reverse("control_plane:machine", kwargs={"name": "a-docker-host"}))

        self.assertNotContains(response, "API_TOKEN")
        self.assertNotContains(response, "PASSWORD")


class WhoeverSweptTests(TestCase):
    """The name a sweep files containers under is not always a machine's name.

    Portainer calls its own environment "local", and a controller filling that
    in has nothing to offer but its own hostname. Run the sweep from a laptop
    and every container on the Docker host is reported as running on the
    laptop: a machine that has never run any of them.
    """

    def setUp(self):
        declare("a-docker-host", "machine", {"name": "a-docker-host", "role": "Docker host", "addresses": ["10.0.0.9"]})
        store(
            CONTAINER_KIND,
            {
                "name": "a-service",
                "host": "a-laptop-that-swept",
                "host_address": "10.0.0.9",
                "state": "running",
                "connection_ref": "a-portainer",
            },
        )

    def test_another_name_in_any_letter_case_finds_the_machine_and_its_page_redirects_there(self):
        self.assertEqual(PolicyNames(hosts={}).machine_for("A-Laptop-That-Swept"), "a-docker-host")
        operator(self.client, "op")

        response = self.client.get(reverse("control_plane:machine", kwargs={"name": "a-laptop-that-swept"}))

        self.assertRedirects(
            response,
            reverse("control_plane:machine", kwargs={"name": "a-docker-host"}),
            fetch_redirect_response=False,
        )


class DeclareFromWhatHQKnowsTests(TestCase):
    """ "Add this machine to HQ" opens a form holding the name and addresses HQ has."""

    def test_the_form_opens_holding_the_seed_and_saving_it_returns_to_the_machine_it_declares(self):
        operator(self.client)
        store("tailscale.device", {"name": "example-host", "online": True, "addresses": ["100.64.0.7"]})
        page = reverse("control_plane:machine", kwargs={"name": "example-host"})
        known = {"name": "example-host", "addresses": ["100.64.0.7", "192.0.2.7"]}
        url = with_query(reverse("control_plane:create"), {"kind": "machine", "next": page, **known})

        form = self.client.get(url).context["form"]
        self.assertEqual({name: form.initial[name] for name in known}, known)

        response = self.client.post(url, form_keyed(known))
        self.assertRedirects(response, page, fetch_redirect_response=False)
        self.assertEqual(machine("example-host").declaration, "example-host")
        labels = [action.label for action in self.client.get(page).context["page"].actions]
        self.assertIn(capability_words(UPDATE_CAPABILITY), labels)


class TailnetDnsRoleTests(TestCase):
    def test_a_machine_the_tailnet_resolves_through_serves_its_dns(self):
        resolver, other = "100.64.0.53", "100.64.0.54"

        def serves(address):
            named = SimpleNamespace(addresses=(address,), presence=None)
            return "tailnet-dns" in {role.id for role in roles_of(named, role_context())}

        for said in ({"split_dns": {"example.com": [resolver]}}, {"nameservers": [resolver]}):
            with self.subTest(said):
                store(
                    "tailscale.dns",
                    {"record": "dns", "nameservers": [], "magic_dns": True, "search_paths": [], **said},
                )
                self.assertEqual((serves(resolver), serves(other)), (True, False))


OPERATOR = Principal("example-operator", "web", frozenset({Capability.READ}))


def a_machine(*hostnames, resources=(), name="probe"):
    """The attributes the resolvers read, and nothing else.

    Deliberately not a real Machine: a section must depend on what a machine
    *declares*, not on how the catalog happens to build one.
    """

    return SimpleNamespace(
        name=name,
        hostnames=tuple(hostnames),
        resources=tuple(resources),
        aliases=(),
        addresses=(),
        runs_hq=False,
        subject=Subject.of(machines=(name,)),
    )


def measure(host, *, pageviews=100, visits=60, sample_interval=1):
    site = AnalyticsSite.objects.create(site_tag=f"tag-{host}", host=host)
    RumDaily.objects.create(
        site=site,
        date=timezone.now().date() - timedelta(days=1),
        dimension=RumDaily.Dimension.PATH,
        value="/",
        pageviews=pageviews,
        visits=visits,
        sample_interval=sample_interval,
    )


def by_id(machine):
    # The names a machine serves are the catalog's grouping by path; here, the ones it is handed.
    with mock.patch("hq.platform.application.machine_context.served_on", return_value=machine.hostnames):
        return {section.id: section for section in sections_for(machine, principal=OPERATOR)}


def names_table(machine):
    """The table of the names ``machine`` serves."""

    (table,) = by_id(machine)["names"].bodies
    return table


class NamesTests(TestCase):
    """One row per name, and what supplies it read from the service model."""

    @classmethod
    def setUpTestData(cls):
        managing_everything()

    def test_a_name_s_parts_say_where_each_leads_and_what_nothing_supplies_says_so(self):
        declare("site-dns", "adguard.rewrite", {"domain": "site.test", "answer": "10.9.9.9"})

        bare, supplied = (row.cells for row in names_table(a_machine("site.test", "bare.test")).rows)

        # Declared once at most, its page is that record's, so it grows no band of them.
        self.assertNotIn("identity", by_id(a_machine("site.test")))
        # The answer, never the name its row already is.
        self.assertEqual((supplied[0].text, supplied[2].text), ("site.test", "10.9.9.9"))
        self.assertIn("site-dns", supplied[2].url)
        self.assertEqual([cell.text for cell in bare[1:5]], [DoesNotApply()] * 4)

    def test_a_part_with_an_open_problem_says_its_worst_in_its_tone(self):
        declare("site-dns", "adguard.rewrite", {"domain": "site.test", "answer": "10.9.9.9"})
        worst = {"claim": "does not answer", "tone": "serious"}

        def about(url, _principal):
            return [worst] if "site-dns" in url else []

        with mock.patch("hq.platform.application.machine_context.problems_about", side_effect=about):
            row = names_table(a_machine("site.test")).rows[0].cells

        said = next(iter(row[2].parts)).status
        self.assertEqual((said.words, said.parts[0].tone, said.pill), ("does not answer", "serious", False))
        self.assertEqual(row[2].link.label, "10.9.9.9")
        self.assertIn("site-dns", row[2].url)

    def test_the_busiest_name_is_first_and_traffic_is_a_column_only_once_one_of_them_is_measured(self):
        """The question a machine page raises is which names carry the traffic."""

        measure("elsewhere.test", pageviews=9999)
        names = a_machine("quiet.test", "dark.test", "busy.test")
        self.assertNotIn("Pageviews", [column.label for column in names_table(names).columns])
        self.assertNotIn("names", by_id(a_machine()))

        measure("busy.test", pageviews=900)
        measure("quiet.test", pageviews=5)

        table = names_table(names)
        self.assertEqual(table.columns[-1].label, "Pageviews")
        self.assertEqual(
            [(row.cells[0].text, row.cells[-1].text) for row in table.rows],
            [("busy.test", "900"), ("quiet.test", "5"), ("dark.test", "unmeasured")],
        )


class ReachedThroughTests(TestCase):
    """A connection named for the machine it reaches is not the machine reading itself."""

    def test_a_connection_named_for_its_machine_is_named_by_its_kind(self):
        provider, kind = next(iter(CONNECTION_LABELS.items()))
        connection(provider, "box", manages=True)
        connection(provider, "example-other", manages=True)
        record = {"name": "box", "aliases": [], "addresses": [], "troubled": {}, "presence": None}
        record["reached_by"] = ["box", "example-other"]

        own, other = (reached_through(record, ref) for ref in record["reached_by"])

        self.assertEqual((own.label, own.title), (kind, "box"))
        self.assertTrue(own.url)
        self.assertIn("example-other", other.label)
        self.assertNotEqual(other.label, own.label)


@override_settings(SEVERINO_SITE_HOST="hq.example.com", ALLOWED_HOSTS=["hq.example.com", "testserver"])
class HQsOwnMachineTests(TestCase):
    """The machine HQ runs on is one that holds an address of its own process."""

    def own(self, *addresses):
        held = frozenset({"127.0.0.1", "::1", *addresses})
        return mock.patch("hq.platform.application.hq_self.host_addresses", return_value=held)

    def test_an_endpoint_two_devices_report_names_neither(self):
        store(
            "tailscale.device",
            *(
                {"name": f"example-{name}", "addresses": [address], "endpoints": ["192.0.2.10:41641"]}
                for name, address in (("laptop", "100.64.0.5"), ("desk", "100.64.0.6"))
            ),
        )

        with self.own("192.0.2.10"):
            self.assertEqual(hq_service().machine, "")

    def test_a_connection_to_it_is_reached_locally(self):
        for name, address in (("example-host", "100.64.0.9"), ("example-other", "100.64.0.10")):
            declare(name, "machine", {"name": name, "addresses": [address]})
        store("adguard.rewrite", {"domain": "hq.example.com", "answer": "100.64.0.9"})

        with self.own():
            found = connection_reach(
                SimpleNamespace(connection_ref=ref, endpoint=f"{host}:22", controller_id="")
                for ref, host in {"address": "100.64.0.9", "name": "example-host", "other": "example-other"}.items()
            )

        for ref in ("address", "name"):
            self.assertEqual((found[ref].network, found[ref].machine.label), ("loopback", "example-host"), ref)
        self.assertNotEqual(found["other"].network, "loopback")
