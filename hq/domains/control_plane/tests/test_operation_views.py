"""The verbs a record's page offers: which are confirmed first, what a
container's reads back, what one cuts, and which unit carries it."""

from datetime import timedelta
from html import unescape
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import escape, strip_tags

from hq.config.serve import HANDOFF
from hq.platform.application import cadence, sweep_verdict
from hq.platform.application.asks import QUEUED, waits_for_person
from hq.platform.application.cadence_testing import controller_arrived
from hq.platform.application.capabilities import command_spec, execute_capability
from hq.platform.application.command_forms import CONFIRMATION
from hq.platform.application.command_routes import command_url
from hq.platform.application.container_stop import stopping
from hq.platform.application.contracts import Effect
from hq.platform.application.controller import ControllerReport, report_operation
from hq.platform.application.history import chains_made
from hq.platform.application.infrastructure import removed
from hq.platform.application.inventory_testing import asked_kinds, nothing_asked, store
from hq.platform.application.machines import ROUTES, Serving
from hq.platform.application.markup_testing import followed
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.resource_capabilities import LIFECYCLE_VERBS, resource_capabilities
from hq.platform.application.resource_operations import ACTION_CAPABILITY, ASKED_ACTION
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.writers import keyed
from hq.platform.application.work_runs import asked_operation
from hq.platform.core.models import AgentAccess
from hq.platform.core.testing import claimed, connection, declare, managing_everything, operator

from ..models import ApprovalRequest, ManagedResource, OperationRequest
from ..observations.portainer import CONTAINER_KIND
from ..provider_inventory import ProviderInventory

Action = OperationRequest.Action
HOST, EDGE = "example-host", "example-edge"
ADDRESSES = {HOST: "192.0.2.10", EDGE: "192.0.2.20"}


def container(name: str, host: str = HOST) -> ManagedResource:
    return declare(name, CONTAINER_KIND, {"connection_ref": "example-portainer", "host": host, "name": name})


class Estate(TestCase):
    def setUp(self):
        managing_everything()
        for name, address in ADDRESSES.items():
            declare(name, "machine", {"name": name, "role": "Docker host", "addresses": [address]})
        operator(self.client)

    def running(self, *containers: dict, state: str = "running") -> None:
        """The container sweep, as the Portainer reader stores it, read before anything in the test asked for it."""

        store(
            CONTAINER_KIND, *({"host": HOST, "state": state, **each} for each in containers), age=timedelta(minutes=1)
        )

    def verb(self, action: str, key: str) -> str:
        return reverse(f"control_plane:{action}", kwargs={"key": key})

    def press(self, action: str, key: str = "example-web", **data: str):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.verb(action, key), form_keyed(data))


class PressTests(Estate):
    def setUp(self):
        super().setUp()
        # A controller that arrived a moment ago, to take what is asked.
        cadence.note_controller()
        self.running({"name": "example-web", "ports": [8080]})
        self.web = container("example-web")

    def test_a_verb_is_confirmed_on_a_page_of_its_own_exactly_when_its_capability_is_destructive(self):
        """So the page and the agents' default, which holds what is destructive, read one declaration."""

        confirmed, destructive = set(), set()
        for action, capability in ACTION_CAPABILITY.items():
            try:
                response = self.client.get(self.verb(action, "example-web"))
            except NoReverseMatch:
                continue  # removal has a view of its own
            self.assertIn(response.status_code, (200, 405), action)
            if response.status_code == 200:
                confirmed.add(action)
            if command_spec(capability).effect is Effect.DESTRUCTIVE:
                destructive.add(action)
        self.assertIn(Action.STOP, confirmed)
        self.assertEqual(confirmed, destructive)

    def test_each_verb_asks_for_the_containers_to_be_read_and_a_refused_one_for_nothing(self):
        for action in (Action.RESTART, Action.START, Action.STOP):
            with self.subTest(action=action):
                nothing_asked()
                self.press(action)
                self.assertTrue(OperationRequest.objects.filter(action=action).exists())
                self.assertEqual(asked_kinds(), [CONTAINER_KIND])

        ManagedResource.objects.filter(pk=self.web.pk).update(enabled=False)
        OperationRequest.objects.all().delete()
        nothing_asked()
        self.press(Action.STOP)
        self.assertEqual((OperationRequest.objects.count(), asked_kinds()), (0, []))

    def test_every_followed_operation_asks_for_its_kind_again_once_reported(self):
        """A sweep already running when it was queued may answer its ask with what it read before it acted."""

        for action in sorted(set(ASKED_ACTION.values())):
            for success in (True, False):
                # A removal that succeeded took its record with it.
                web = ManagedResource.objects.filter(key="example-web").first() or container("example-web")
                operation = OperationRequest.objects.create(
                    resource=web,
                    action=action,
                    idempotency_key=f"report-{action}-{success}",
                    input={"generation": web.generation},
                    **claimed(),
                )
                nothing_asked()
                report = ControllerReport(success=success, observed_generation=web.generation, status={})
                with self.subTest(action=action, success=success), self.captureOnCommitCallbacks(execute=True):
                    report_operation(str(operation.id), report, controller_id="example-controller")
                self.assertEqual(asked_kinds(), [CONTAINER_KIND])

    def test_a_press_no_claim_takes_says_why(self):
        self.press(Action.STOP)
        # Asked by an agent while agents are paused.
        OperationRequest.objects.update(requested_interface="mcp")
        AgentAccess.objects.update_or_create(pk=1, defaults={"paused": True})

        standing = asked_operation("example-web", Action.STOP).standing

        self.assertEqual(standing.state, QUEUED)
        self.assertIn("paused", standing.note)

        # Its controller silent, it still waits its turn, since one that reports takes it.
        controller_arrived(timedelta(days=1))
        standing = asked_operation("example-web", Action.STOP).standing

        self.assertEqual(standing.state, QUEUED)
        for why in ("Starts when a controller reports", "paused"):
            self.assertIn(why, standing.note)

    def test_an_operations_answer_is_whole_on_its_own_page_which_its_records_history_opens(self):
        run = OperationRequest.objects.create(
            resource=self.web,
            action=Action.RESTART,
            idempotency_key="example-answered",
            state=OperationRequest.State.SUCCEEDED,
            completed_at=timezone.now(),
            result={"message": "Restarted", "status": {"example_detail": "example-answer"}},
        )
        page = reverse("jobs:run", kwargs={"pk": run.pk})

        history = self.client.get(reverse("control_plane:detail", kwargs={"key": "example-web"}))

        self.assertContains(history, page)
        self.assertNotContains(history, "example-answer")
        self.assertContains(self.client.get(page), "example-answer")

    def test_the_chain_of_a_verb_opens_its_operation_whose_page_leads_on_to_the_record(self):
        self.press(Action.STOP)
        # Filed in no workflow, as work HQ asks for itself is.
        OperationRequest.objects.update(instance=None)
        run = OperationRequest.objects.get()
        page = reverse("jobs:run", kwargs={"pk": run.pk})

        self.assertIn(page, {step.opens for step in chains_made(run)})
        (acts_on,) = (fact for fact in self.client.get(page).context["view"].body()[1].body if fact.label == "Target")
        self.assertEqual(acts_on.value.items[0].url, reverse("control_plane:detail", kwargs={"key": "example-web"}))

    def test_the_page_follows_the_read_and_then_offers_start(self):
        page = reverse("control_plane:detail", kwargs={"key": "example-web"})

        def visited() -> list[str]:
            """What the page's own ask still waits for."""

            ask = form_keyed({"subject": "resource", "name": "example-web"})
            headers = {"X-Requested-With": "XMLHttpRequest"}
            return followed(self.client.post(reverse("control_plane:visit"), ask, headers=headers))

        def offered() -> set[str]:
            html = self.client.get(page).content.decode()
            return {verb for verb in (Action.START, Action.STOP) if self.verb(verb, "example-web") in html}

        nothing_asked()
        self.assertEqual(offered(), {Action.STOP})
        self.press(Action.STOP)
        self.assertEqual(visited(), ["estate"])

        self.running({"name": "example-web", "ports": [8080]}, state="exited")
        now = timezone.now()
        ProviderInventory.objects.filter(kind=CONTAINER_KIND).update(read_at=now)
        sweep_verdict.rows_reported({kind: {"ok": True, "records": []} for kind in sweep_verdict.clocks()}, now)
        self.assertEqual((visited(), offered()), ([], {Action.START}))


class RemovalTests(TestCase):
    def test_removing_a_dns_record_says_what_that_record_does(self):
        for name, record_type, content, said in (
            ("example.com", "MX", ".", "try to deliver to example.com"),
            ("example.com", "MX", "mx.example.com", "may stop arriving"),
            ("example.com", "TXT", '"v=spf1 -all"', "Mail from example.com may be marked as spam"),
            ("_dmarc.example.com", "TXT", '"v=DMARC1; p=reject"', "Mail faking example.com"),
            ("a._domainkey.example.com", "TXT", '"v=DKIM1; p=abc"', "signed with this key"),
            ("b._domainkey.example.com", "TXT", '"v=DKIM1; p="', "()"),
            ("example.com", "TXT", '"example-site-verification=abc"', "example.com is yours"),
            ("example.com", "TXT", '"hello"', "()"),
        ):
            with self.subTest(name, content=content):
                spec = {"zone": "example.com", "name": name, "record_type": record_type, "content": content}
                managing_everything()
                record = ManagedResource(key="example", kind="cloudflare.dns_record", spec=spec)
                self.assertIn(said, str(removed(None, record).warnings))


class StopTests(Estate):
    """What a stop takes with it is said before it is pressed, by what was read of the container."""

    def setUp(self):
        super().setUp()
        self.running(
            {"name": "example-portainer", "ports": [9000]},
            {"name": "example-web", "ports": [8080]},
            {"name": "example-agent", "host": EDGE, "ports": [9000]},
        )
        for name, host in (("example-portainer", HOST), ("example-web", HOST), ("example-agent", EDGE)):
            container(name, host)

    def said(self, key: str) -> list[str]:
        warnings = stopping(None, ManagedResource.objects.get(key=key)).warnings
        page = strip_tags(self.client.get(self.verb(Action.STOP, key)).content.decode())
        for each in warnings:
            self.assertIn(each if isinstance(each, str) else each.command, unescape(page))
        return [str(each) for each in warnings]

    def test_only_the_container_hq_reaches_docker_through_cuts_hq_off_and_says_how_to_start_it_again(self):
        # One reached on loopback is on its controller's own machine, whatever publishes that port elsewhere.
        for endpoint in ("http://192.0.2.10:9000", "http://127.0.0.1:9000"):
            with self.subTest(endpoint=endpoint):
                reader = connection("portainer", "example-portainer", manages=True, controller_id=HOST)
                reader.endpoint, reader.reaches = endpoint, [HOST, EDGE]
                reader.save(update_fields=["endpoint", "reaches"])
                cut, again = self.said("example-portainer")
                self.assertIn(f"containers on {HOST} and {EDGE} until it starts.", cut)
                self.assertIn("docker start example-portainer", again)
                self.assertEqual((self.said("example-web"), self.said("example-agent")), ([], []))

    def test_hqs_own_goes_offline_or_restarts_by_what_runs_it(self):
        with mock.patch("hq.platform.application.container_stop.is_own", return_value=True):
            offline = self.said("example-web")
            with mock.patch.dict("os.environ", {HANDOFF: "3"}):
                restarts = self.said("example-web")
        self.assertEqual((offline[0], restarts[0]), ("HQ goes offline.", "HQ stops, then systemd starts it again."))
        self.assertIn("docker start example-web", offline[1])
        self.assertIn("systemctl stop", restarts[1])
        self.assertIn("systemctl start", restarts[2])

    def test_an_approval_and_a_container_chosen_on_the_command_page_say_it_before_the_press(self):
        agent = Principal("example-agent", "mcp", frozenset(Capability))
        page = command_url(ACTION_CAPABILITY[Action.STOP])
        with mock.patch("hq.platform.application.container_stop.is_own", return_value=True):
            held = execute_capability(ACTION_CAPABILITY[Action.STOP], keyed(), principal=agent, target="example-web")
            self.assertEqual(held["status"], "awaiting_approval")
            card = self.client.get(waits_for_person(ApprovalRequest.objects.get()).url, follow=True)
            chosen = self.client.post(page, form_keyed({"__target": "example-web", CONFIRMATION: "on"}))
            self.assertFalse(OperationRequest.objects.exists())
            shown = self.client.get(chosen.url)
            self.client.post(chosen.url, form_keyed({"__target": "example-web", CONFIRMATION: "on"}))
        for each in (card, shown):
            self.assertContains(each, "HQ goes offline.")
            self.assertContains(each, "sudo docker start example-web")
        self.assertEqual(OperationRequest.objects.get().action, Action.STOP)

    def test_what_hq_is_served_and_signed_in_to_through_says_so(self):
        for name, said in (("hq.example.com", "HQ goes offline."), ("id.example.com", "Nobody can sign in to HQ")):
            held = {(HOST, "example-web"): Serving(through=((ROUTES, (name,)),))}
            with (
                self.subTest(name),
                mock.patch("hq.platform.application.container_stop.served_by", return_value=held),
                mock.patch("hq.platform.application.container_stop.hq_hostnames", return_value=("hq.example.com",)),
                mock.patch("hq.platform.application.container_stop.sign_in_hostname", return_value="id.example.com"),
            ):
                self.assertIn(said, self.said("example-web")[0])


@override_settings(SEVERINO_SITE_HOST="hq.example.com", ALLOWED_HOSTS=["hq.example.com", "testserver"])
class UnitTests(Estate):
    """A container whose label names the systemd unit that runs it is stopped,
    started and restarted through that unit, which HQ reaches only on the
    machine HQ runs on: there the verbs name the unit, elsewhere they say why not."""

    def setUp(self):
        super().setUp()
        self.running(
            {"name": "here", "ports": [9000], "unit": "example-here.service"},
            {"name": "there", "host": EDGE, "unit": "example-there.service"},
            {"name": "alone", "host": EDGE},
        )
        for name, host in (("here", HOST), ("there", EDGE), ("alone", EDGE)):
            container(name, host)
        # HQ's own host has this address, so the machine holding it runs HQ.
        here = frozenset({"127.0.0.1", "::1", ADDRESSES[HOST]})
        self.enterContext(mock.patch("hq.platform.application.hq_self.host_addresses", return_value=here))

    def offered(self, key: str) -> dict:
        actions = resource_capabilities(ManagedResource.objects.get(key=key)).actions
        return {verb: allowed for verb, allowed in actions.items() if verb in LIFECYCLE_VERBS}

    def test_on_hqs_machine_a_stop_names_the_unit_which_starts_it_again(self):
        reader = connection("portainer", "example-portainer", manages=True)
        reader.endpoint, reader.reaches = "http://192.0.2.10:9000", [HOST, EDGE]
        reader.save(update_fields=["endpoint", "reaches"])
        self.assertTrue(self.offered("here")["stop"].enabled)
        self.assertTrue(self.offered("alone")["stop"].enabled, "no unit runs it, so any machine's will do")
        for page in (self.verb("detail", "here"), self.verb("stop", "here")):
            self.assertContains(self.client.get(page), 'data-run-by-unit="example-here.service"')
        said = strip_tags(self.client.get(self.verb("stop", "here")).content.decode())
        self.assertIn("sudo systemctl start example-here.service", said)
        self.assertNotIn("docker start", said)

    def test_elsewhere_each_verb_says_why_and_is_refused(self):
        offered = self.offered("there")
        (reason,) = {allowed.reason for allowed in offered.values()}
        self.assertTrue(reason)
        self.assertFalse(any(allowed.enabled for allowed in offered.values()))
        self.assertContains(self.client.get(self.verb("detail", "there")), escape(reason))

        self.press("stop", "there")
        agent = Principal("example-agent", "mcp", frozenset(Capability))
        result = execute_capability(ACTION_CAPABILITY["restart"], keyed(), principal=agent, target="there")
        self.assertEqual(result["error"]["message"], reason)
        self.assertFalse(OperationRequest.objects.exists())
