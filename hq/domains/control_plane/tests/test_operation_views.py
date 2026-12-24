"""The verbs a record's page offers: which are confirmed first, what a
container's reads back, what one cuts, and which unit carries it."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import strip_tags

from hq.platform.application import cadence
from hq.platform.application.asks import QUEUED
from hq.platform.application.cadence_testing import controller_arrived
from hq.platform.application.capabilities import command_spec, execute_capability
from hq.platform.application.contracts import Effect
from hq.platform.application.controller import ControllerReport, report_operation
from hq.platform.application.history import chains_made
from hq.platform.application.inventory_testing import store
from hq.platform.application.markup_testing import followed
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.resource_capabilities import LIFECYCLE_VERBS, channels_inside, resource_capabilities
from hq.platform.application.resource_operations import ACTION_CAPABILITY, ASKED_ACTION
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.writers import keyed
from hq.platform.application.work_runs import asked_operation
from hq.platform.core.models import AgentAccess
from hq.platform.core.testing import connection, declare, managing_everything, operator

from ..models import ManagedResource, OperationRequest, ReadRequest
from ..observations.portainer import CONTAINER_KIND
from ..provider_inventory import ProviderInventory

Action = OperationRequest.Action
HOST, EDGE = "example-host", "example-edge"
ADDRESSES = {HOST: "192.0.2.10", EDGE: "192.0.2.20"}


def container(name: str, host: str = HOST) -> ManagedResource:
    return declare(name, CONTAINER_KIND, {"connection_ref": "example-portainer", "host": host, "name": name})


def asked() -> set[str]:
    return set(ReadRequest.objects.values_list("kind", flat=True))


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
                ReadRequest.objects.all().delete()
                self.press(action)
                self.assertTrue(OperationRequest.objects.filter(action=action).exists())
                self.assertEqual(asked(), {CONTAINER_KIND})

        ManagedResource.objects.filter(pk=self.web.pk).update(enabled=False)
        for made in (OperationRequest, ReadRequest):
            made.objects.all().delete()
        self.press(Action.STOP)
        self.assertEqual((OperationRequest.objects.count(), asked()), (0, set()))

    def test_every_followed_operation_asks_for_its_kind_again_once_reported(self):
        """A sweep already running when it was queued may answer its ask with what it read before it acted."""

        now = timezone.now()
        lease = {"claimed_at": now, "lease_expires_at": now + timedelta(minutes=5)}
        for action in sorted(set(ASKED_ACTION.values())):
            for success in (True, False):
                # A removal that succeeded took its record with it.
                web = ManagedResource.objects.filter(key="example-web").first() or container("example-web")
                operation = OperationRequest.objects.create(
                    resource=web,
                    action=action,
                    state=OperationRequest.State.CLAIMED,
                    idempotency_key=f"report-{action}-{success}",
                    input={"generation": web.generation},
                    claimed_by="example-controller",
                    **lease,
                )
                ReadRequest.objects.all().delete()
                report = ControllerReport(success=success, observed_generation=web.generation, status={})
                with self.subTest(action=action, success=success), self.captureOnCommitCallbacks(execute=True):
                    report_operation(str(operation.id), report, controller_id="example-controller")
                self.assertEqual(asked(), {CONTAINER_KIND})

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
        (acts_on,) = (fact for fact in self.client.get(page).context["view"].body()[0].body if fact.label == "Acts on")
        self.assertEqual(acts_on.value.url, reverse("control_plane:detail", kwargs={"key": "example-web"}))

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

        self.assertEqual(offered(), {Action.STOP})
        self.press(Action.STOP)
        self.assertEqual(visited(), ["estate"])

        self.running({"name": "example-web", "ports": [8080]}, state="exited")
        ProviderInventory.objects.filter(kind=CONTAINER_KIND).update(read_at=timezone.now())
        self.assertEqual((visited(), offered()), ([], {Action.START}))


class CutsItselfTests(Estate):
    """A stop that cuts HQ's own way to a machine says so before it is pressed."""

    def setUp(self):
        super().setUp()
        self.running(
            {"name": "example-portainer", "ports": [9000]},
            {"name": "example-web", "ports": [8080]},
            {"name": "example-agent", "host": EDGE, "ports": [9000]},
        )
        self.portainer = container("example-portainer")
        container("example-web")
        container("example-agent", EDGE)

    def reached_at(self, endpoint: str) -> None:
        reader = connection("portainer", "example-portainer", manages=True, controller_id=HOST)
        reader.endpoint, reader.reaches = endpoint, [HOST, EDGE]
        reader.save(update_fields=["endpoint", "reaches"])

    def warned(self, key: str) -> str:
        """What stopping ``key`` warns of, or nothing."""

        html = self.client.get(self.verb(Action.STOP, key)).content.decode()
        return strip_tags(html) if 'data-cuts-connection="example-portainer"' in html else ""

    def test_only_the_container_hqs_connection_runs_in_warns_and_says_how_to_start_it_again(self):
        # One reached on loopback is on its controller's own machine, whatever publishes that port elsewhere.
        for endpoint in ("http://192.0.2.10:9000", "http://127.0.0.1:9000"):
            with self.subTest(endpoint=endpoint):
                self.reached_at(endpoint)
                for said in ("cannot start it again", "docker start example-portainer", EDGE):
                    self.assertIn(said, self.warned("example-portainer"))
                self.assertEqual((self.warned("example-web"), self.warned("example-agent")), ("", ""))

    def test_a_container_acting_through_another_connection_can_still_be_started(self):
        self.reached_at("http://192.0.2.10:9000")
        self.portainer.spec = {**self.portainer.spec, "connection_ref": "example-other-portainer"}
        self.assertEqual(
            [(each.connection_ref, each.carries_its_verbs) for each in channels_inside(self.portainer)],
            [("example-portainer", False)],
        )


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
        self.assertIn(reason, self.client.get(self.verb("detail", "there")).content.decode())

        self.press("stop", "there")
        agent = Principal("example-agent", "mcp", frozenset(Capability))
        result = execute_capability(ACTION_CAPABILITY["restart"], keyed(), principal=agent, target="there")
        self.assertEqual(result["error"]["message"], reason)
        self.assertFalse(OperationRequest.objects.exists())
