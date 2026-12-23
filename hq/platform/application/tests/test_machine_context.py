"""A machine page grows a band because a resolver produced one.

The point of the registry is that the page never learns what a band means, so
these prove the resolvers rather than the template: what a machine can say about
its own names, and what it correctly refuses to say.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.analytics.models import AnalyticsSite, RumDaily
from hq.platform.core.testing import declare, managing_everything

from ..absence import DoesNotApply
from ..facts import Subject
from ..machine_context import sections_for
from ..security import Capability, Principal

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

        # The answer, never the name its row already is.
        self.assertEqual((supplied[0].text, supplied[2].text), ("site.test", "10.9.9.9"))
        self.assertIn("site-dns", supplied[2].url)
        self.assertEqual([cell.text for cell in bare[1:5]], [DoesNotApply()] * 4)

    def test_a_part_with_an_open_problem_says_its_worst_in_its_tone(self):
        declare("site-dns", "adguard.rewrite", {"domain": "site.test", "answer": "10.9.9.9"})
        worst = {"claim": "does not answer", "status": "serious"}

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


class IdentityTests(TestCase):
    """The records a machine's node holds (test_topology's OneNodePerThingTests) are a band once there are two."""

    def test_a_machine_declared_once_is_its_own_page_and_grows_no_band(self):
        declare("box", "machine", {"name": "box"})

        self.assertNotIn("identity", by_id(a_machine(name="box")))


class ReachedThroughTests(TestCase):
    """A connection named for the machine it reaches is not the machine reading itself."""

    def test_a_connection_named_for_its_machine_is_named_by_its_kind(self):
        from hq.domains.control_plane.connection_kinds import CONNECTION_LABELS
        from hq.platform.core.testing import connection

        from ..machine_context import reached_through

        provider, kind = next(iter(CONNECTION_LABELS.items()))
        connection(provider, "box", manages=True)
        connection(provider, "example-other", manages=True)
        record = {
            "name": "box",
            "aliases": [],
            "addresses": [],
            "reached_by": ["box", "example-other"],
            "troubled": {},
            "presence": None,
        }

        own, other = (reached_through(record, ref) for ref in record["reached_by"])

        self.assertEqual((own.label, own.title), (kind, "box"))
        self.assertTrue(own.url)
        self.assertIn("example-other", other.label)
        self.assertNotEqual(other.label, own.label)
