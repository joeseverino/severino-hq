"""The name is the join, and nothing stores the tie twice.

HQ's infrastructure half relates to almost nothing and its knowledge half
relates to everything. What connects them is already on both sides: a project
says where it is published, a document says which system it is about, an audit
entry says which object it changed. These prove the page reads those rather than
asking for a column that points at infrastructure.
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.text import capfirst

from hq.domains.analytics.models import AnalyticsSite, RumDaily
from hq.domains.projects.models import Project
from hq.platform.application.markup_testing import text
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, operator

from ..containers.state import ContainerState, HealthCheck
from ..machines import Machine
from ..path_model import Hop, Route
from ..security import web_principal
from ..service_context import _health_detail, sections_for, service_summary, walked
from ..services import prospects
from ..tailnet import Device
from ..topology import derive_topology


def a_service(hostname="probe.example.com"):
    declare(
        "probe-dns",
        "adguard.rewrite",
        {"domain": hostname, "answer": "203.0.113.1"},
        generation=1,
        observed_generation=1,
    )
    return prospects((hostname,))[0]


def tile(service, label):
    """The summary's item headed ``label``, or None where the page has none."""
    return next((item for item in service_summary(service) if item.label.startswith(label)), None)


class JoinTests(TestCase):
    """What another domain says of a hostname is read by the hostname, and only that hostname's."""

    def test_the_project_that_says_it_is_published_here_is_this_services_project(self):
        a_service()

        def project():
            return tile(prospects(("probe.example.com",))[0], "Project")

        found = Project.objects.create(
            name="A Project", slug="a-project", status="active", public_url="https://elsewhere.example.com"
        )
        self.assertIsNone(project())

        found.public_url = "https://probe.example.com"
        found.save()
        self.assertEqual((project().value.label, project().detail), ("A Project", ()))

        found.repository_url = "https://github.com/example/a-project"
        found.save()
        read = mock.Mock(short="example/a-project", pull_requests=[1, 2], head={}, production={})
        with mock.patch("hq.platform.application.service_context.repository_for", return_value=read):
            # Each part of its repository is a line of its own.
            self.assertEqual(project().detail[:2], ("example/a-project", "2 open pull requests"))

    def test_a_measured_name_says_its_traffic_and_how_it_was_counted(self):
        service = a_service()
        measure("someone-else.example.com")
        # Never "0 pageviews": that reads as a dead site, where nobody measured one.
        self.assertIsNone(tile(service, "Traffic"))

        reading = measure("probe.example.com")
        self.assertEqual(
            (tile(service, "Traffic").value, tile(service, "Traffic").detail),
            ("120 pageviews", ("90 visits", "counted")),
        )

        reading.sample_interval = 10
        reading.save()
        self.assertEqual(tile(service, "Traffic").detail, ("90 visits", "sampled 1 in 10"))


def measure(host, *, pageviews=120, visits=90):
    """A day's traffic counted for ``host``."""
    return RumDaily.objects.create(
        site=AnalyticsSite.objects.create(site_tag=f"tag-{host}", host=host),
        date=timezone.now().date() - timedelta(days=1),
        dimension=RumDaily.Dimension.PATH,
        value="/",
        pageviews=pageviews,
        visits=visits,
        sample_interval=1,
    )


class HealthDetailTests(SimpleTestCase):
    def test_each_part_is_a_line_of_its_own_and_said_once(self):
        passing = "Health check passing when last read."
        for check, detail, said in (
            (HealthCheck.UNHEALTHY, "Nothing answers.", ("health check failing", "Nothing answers.")),
            (None, "Nothing answers.", ("Nothing answers.",)),
            (HealthCheck.HEALTHY, passing, (passing,)),
        ):
            with self.subTest(check=check):
                health = SimpleNamespace(label="Example", detail=detail)
                found = _health_detail(SimpleNamespace(container=SimpleNamespace(check=check), health=health))
                self.assertEqual(found, said)


class ActivityTests(TestCase):
    def test_a_service_shows_the_changes_to_the_records_behind_its_name_and_no_others(self):
        """A row of another type whose id spells the same key is another record's."""
        service = a_service()
        change, *others = (
            AuditLog.objects.create(action="updated", **row)
            for row in (
                {"object_type": "ManagedResource", "metadata": {"subject": "probe-dns"}},
                {"object_type": "ManagedResource", "metadata": {"subject": "unrelated"}},
                {"object_type": "projects.Project", "object_id": "probe-dns"},
            )
        )

        (changes,) = (section for section in sections_for(service) if section.id == "recent-changes")

        shown = {event.pk for line in changes.bodies[0].lines for event in line.events}
        self.assertIn(change.pk, shown)
        self.assertFalse(shown & {row.pk for row in others})


class TopologyWindowTests(TestCase):
    def test_a_node_names_the_window_its_traffic_was_counted_over(self):
        user = operator(self.client)
        a_service("measured.example.com")
        measure("measured.example.com")
        (node,) = [node for node in derive_topology(principal=web_principal(user)).nodes if node.pageviews]

        with mock.patch("hq.domains.control_plane.topology_views.HOST_TRAFFIC_DAYS", 30):
            body = self.client.get(reverse("control_plane:topology"), {"focus": node.id})

        self.assertIn("in the last 30 days", text(body))


class StepsTests(SimpleTestCase):
    def test_a_machine_the_proxy_and_what_it_forwards_to_share_is_one_step(self):
        steps = (
            ("network", "100.64.0.1"),
            ("machine", "example-box"),
            ("ingress", "192.0.2.1:8000"),
            ("upstream", "192.0.2.1:8000"),
            ("machine", "example-box"),
            ("container", "example-web"),
        )
        route = Route("internal DNS", tuple(Hop(kind, capfirst(kind), name) for kind, name in steps))

        self.assertEqual([hop.step for hop in route.line_hops], ["network", "machine", "ingress", "container"])


class ObservedHealthTests(SimpleTestCase):
    """A hop no declaration supplies reads its health from the machine it lands on, or shows none."""

    def test_a_step_shows_what_was_read_of_the_machine_and_nothing_where_nothing_was(self):
        def box(presence=True, containers=()):
            device = Device(name="example-box", online=presence) if presence is not None else None
            return Machine(name="example-box", presence=device, containers=containers)

        def app(state):
            return (SimpleNamespace(name="app", state=state),)

        link, machine = ("network", "100.64.0.1"), ("machine", "example-box")
        container, upstream = ("container", "app"), ("upstream", "app:80")
        running, restarting = app(ContainerState.RUNNING), app(ContainerState.RESTARTING)
        for name, hops, found, step, said in (
            ("a machine", (machine,), box(), "machine", ("Online", "good")),
            ("a machine HQ does not know", (machine,), None, "machine", None),
            ("the link to a machine", (link, machine), box(), "network", ("Connected", "good")),
            ("the link to one offline", (link, machine), box(presence=False), "network", ("Disconnected", "serious")),
            ("the link to one off the tailnet", (link, machine), box(presence=None), "network", None),
            ("a link that lands nowhere", (link,), box(), "network", None),
            (
                "its container",
                (machine, upstream, container),
                box(containers=restarting),
                "container",
                ("Restarting", "serious"),
            ),
            ("a container not running there", (machine, container), box(), "container", None),
            ("a container on no machine", (container,), box(containers=running), "container", None),
            ("a step no reading covers", (("dns", "example.com"),), box(), "dns", None),
        ):
            # A network hop carries its address as its detail too, as paths builds it.
            route = Route(
                "internal DNS",
                tuple(Hop(kind, capfirst(kind), at, detail=at if kind == "network" else "") for kind, at in hops),
            )
            held = {(found.name, each.name): each for each in found.containers} if found else {}
            with (
                self.subTest(name),
                mock.patch("hq.platform.application.machines.machine", return_value=found),
                mock.patch(
                    "hq.platform.application.machines.running_on", side_effect=lambda *at, held=held: held.get(at)
                ),
            ):
                hops = walked(SimpleNamespace(claims=()), route).hops
                states = next(hop.states for hop in hops if hop.step == step)
                self.assertEqual([(str(each), each.tone) for each in states], [said] if said else [])
