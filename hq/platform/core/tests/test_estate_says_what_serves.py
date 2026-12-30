"""What serves a name, which container answers it and whether that runs: one
fact, whichever page or record says it, over every name and container of an
estate whose proxies and apps Docker's ports say nothing of."""

from django.test import TestCase, tag
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.containers.running import running_containers
from hq.platform.application.findings.derived import raised_findings
from hq.platform.application.infrastructure import resource_health
from hq.platform.application.machine_ports import of_container, ports_and_ways_out, tailnet_ports
from hq.platform.application.machines import machine_index, served_by
from hq.platform.application.markup_testing import elements
from hq.platform.application.outward_links import served_sites
from hq.platform.application.projection import projection_scope
from hq.platform.application.resource_context import record_status
from hq.platform.application.security import cli_principal
from hq.platform.application.service_context import missing_facets
from hq.platform.application.service_list import listed_service, listed_services, serialize_service
from hq.platform.application.topology import topology_as_told
from hq.platform.application.topology_lenses import apply_lens, lens_for
from hq.platform.application.whereabouts import holders, ports_held
from hq.platform.core import seeds
from hq.platform.core.example_estate.docker import FRONT_DOOR
from hq.platform.core.example_estate.loopback import DEVICE_NAME, LOOPBACK, SHARED_PORT, TRAPPED_PORT, TWIN
from hq.platform.core.example_estate.names import BUILT, EDGE, EDGE_PROXY, LAN, MACHINE
from hq.platform.core.example_estate.testing import sign_in, throwaway_media

ANSWERED = {"served", "external", "redirect", "ingress"}
PROXIES = {MACHINE: FRONT_DOOR, EDGE: EDGE_PROXY}


@tag("walk")
class WhatServesWhatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(throwaway_media())
        with seeds.built("host-network") as owner:
            cls.user = owner

    def setUp(self):
        self.enterContext(projection_scope())
        sign_in(self.client, self.user)

    def test_a_name_says_what_its_path_ends_at(self):
        serving = {at: found.names for at, found in served_by().items()}
        sites = dict(served_sites())
        apps = {(item.machine.name, item.running.name): item for item in running_containers()}
        listed = listed_services()
        with self.subTest("a name for a device nothing serves is a record alone"):
            self.assertNotIn(DEVICE_NAME, {service.hostname for service in listed})
        for service in listed:
            route = service.path.primary
            if route is None:
                continue
            end, origin = service.path.answers, service.origin
            answered = any(hop.step in ANSWERED for hop in route.hops)
            missing = {facet.id for facet in missing_facets(service) if not facet.observed}
            with self.subTest("the machine and the container", name=service.hostname):
                if route.forwards:
                    # Each upstream here is on the machine the request had reached.
                    self.assertEqual(end.machine, next(hop.name for hop in route.hops if hop.step == "machine"))
                    self.assertTrue(end.container, end.address)
                    self.assertIn(service.hostname, serving[end.machine, end.container])
            with self.subTest("that it is answered", name=service.hostname):
                self.assertFalse(answered and service.health.label == "No proxy host")
                self.assertFalse(answered and "runtime" in missing)
            with self.subTest("the certificate it is served", name=service.hostname):
                if any(hop.certificate and hop.certificate.name for hop in route.hops):
                    self.assertNotIn("certificate", missing)
            with self.subTest("each part its path shows", name=service.hostname):
                shown = {"proxy"} if any(hop.step == "ingress" and hop.source for hop in route.hops) else set()
                shown |= {"certificate"} if any(each.name for each in route.certificates) else set()
                present = {facet["id"] for facet in serialize_service(service)["facets"] if facet["present"]}
                self.assertLessEqual(shown, present)
            with self.subTest("where it is sent on to", name=service.hostname):
                if route.redirects_to:
                    self.assertIn(route.redirects_to, origin.headline)
                    self.assertFalse(origin.parked)
            with self.subTest("the site itself", name=service.hostname):
                if (served := next((hop for hop in route.hops if hop.step == "served"), None)) and origin:
                    self.assertIn(served.name, origin.headline)
                if site := sites.get(service.hostname):
                    app = apps.get((origin.host, origin.container)) if origin else None
                    for page in (service.url, *([app.url] if app else [])):
                        links = {link.attrs.get("href") for link in elements(self.client.get(page), "a")}
                        self.assertIn(site, links, page)

    def test_the_map_shows_a_problem_on_whatever_an_open_finding_is_about(self):
        whole = topology_as_told(principal=cli_principal())
        shown = {node.id for node in apply_lens(whole, lens_for("attention")).nodes}
        about = {whole.holding(each.subject) for each in raised_findings(principal=cli_principal()) if each.asks}
        self.assertTrue(about - {""})
        self.assertLessEqual(about - {""}, shown)
        for node in whole.nodes:
            if node.status_url:
                with self.subTest("the page its words lead to says the problem", node=node.id):
                    self.assertContains(self.client.get(node.status_url), "data-notification-row")

    def test_a_container_says_how_docker_last_found_it_and_holds_a_port_only_while_it_runs(self):
        records = {
            (each.spec["host"], each.spec["name"]): each
            for each in ManagedResource.objects.filter(kind="portainer.container")
        }
        raised = {(finding.rule, finding.part) for finding in raised_findings(principal=cli_principal())}
        stopped, held = 0, dict[tuple[str, int], set[str]]()
        for item in running_containers():
            at = item.machine.name, item.running.name
            running = item.running.state.running
            for port in ports_held(*at):
                held.setdefault((at[0], port), set()).add(at[1])
            with self.subTest("the machine's reverse proxy stays on its network", container=at):
                if PROXIES[at[0]] == at[1]:
                    self.assertFalse({"own-network", "ports-bound"} & {each.check.id for each in item.hardening.unmet})
            with self.subTest("its state", container=at):
                self.assertEqual(resource_health(records[at])["state"] == "healthy", running)
            if running:
                continue
            stopped += 1
            with self.subTest("what it holds", container=at):
                self.assertEqual(ports_held(*at), ())
            serving = served_by().get(at)
            with self.subTest("what it serves", container=at):
                down = (
                    [name for name in serving.names if listed_service(name).health.tone == "serious"] if serving else []
                )
                self.assertEqual((down, serving.through if serving else ()), ([*serving.names] if serving else [], ()))
            with self.subTest("what it asks for", container=at):
                if not serving:
                    self.assertEqual([rule for rule, part in raised if part == at[1]], [])
                self.assertNotContains(self.client.get(item.url), "Mark as intended")
        self.assertTrue(stopped)
        for (machine, port), names in held.items():
            with self.subTest("one port of one address, one container", machine=machine, port=port):
                self.assertEqual({*holders(machine, port, at=LOOPBACK), *holders(machine, port, at=LAN)}, names)
                self.assertLessEqual(len(holders(machine, port, at=LOOPBACK)), 1)
                self.assertLessEqual(len(holders(machine, port, at=LAN)), 1)
        named = {name for _machine, name in records}
        for at, port in tailnet_ports().items():
            with self.subTest(port=at):
                said = named & {*port.serves}
                # A port nobody holds is at most one container's, by what its image exposes.
                self.assertEqual(said, held.get(at, said))
                self.assertLessEqual(len(said), 1)

    def test_a_port_opened_from_elsewhere_names_no_app_published_on_loopback_alone(self):
        machine = machine_index().named(MACHINE)
        ports = ports_and_ways_out(machine).ports
        opened = [port for port in ports if "honeypot" in [path["target"]["name"] for path in port["paths"]]]
        self.assertIn(TRAPPED_PORT, [port["port"] for port in opened])
        self.assertEqual([port["containers"] for port in opened], [[]] * len(opened))
        (own,) = of_container(machine, BUILT).ports
        self.assertEqual((own["port"], own["state"], own["paths"]), (TRAPPED_PORT, "this machine only", []))
        shared = [port["containers"] for port in ports if port["port"] == SHARED_PORT]
        self.assertEqual(shared, [[TWIN], ["forgejo"]])
        # A path from the machine itself reaches loopback.
        (panel,) = of_container(machine, "portainer").ports
        self.assertEqual({path["target"]["container"] for path in panel["paths"]}, {"portainer"})

    def test_a_record_asks_for_attention_only_where_something_is_wrong_with_it(self):
        asking = {
            record.key: status.label
            for record in ManagedResource.objects.all()
            for status in (record_status(record),)
            if status.tone in ("attention", "serious")
        }

        self.assertEqual(asking, {})
        page = self.client.get(reverse("control_plane:list")).content.decode()
        self.assertNotRegex(page, r"\d needs? attention")

    def test_a_name_is_routed_by_every_container_its_request_meets_before_the_one_that_answers(self):
        met = {
            (does, at, name)
            for at, found in served_by().items()
            for does, names in found.through
            for name in names
            if does != "resolves"
        }

        for service in listed_services():
            route = service.path.primary
            if route is None or not any(hop.step == "ingress" for hop in route.hops):
                continue
            on = next(hop.name for hop in route.hops if hop.step == "machine")
            before = {("signs_in", (at, hop.name)) for at, hop in route.on_machines if hop.step == "sign_in"}
            before.add(("routes", (on, PROXIES[on])))
            with self.subTest(name=service.hostname):
                self.assertEqual({(does, at) for does, at, name in met if name == service.hostname}, before)
