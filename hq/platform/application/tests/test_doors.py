from unittest import mock

from django.test import SimpleTestCase

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.jobs.runner import SCHEDULER

from ..doors import Attribution
from ..security import (
    CONTROLLER_INTERFACE,
    INTERNAL_INTERFACE,
    JOB_INTERFACE,
    MCP_INTERFACE,
    WEB_INTERFACE,
    internal_principal,
)


def _named(names):
    return mock.patch("hq.platform.application.doors.client_names", return_value=names)


class MachineryTests(SimpleTestCase):
    def test_hqs_own_machinery_reads_alike_through_its_door_and_inside_hq(self):
        """The principal HQ's own work binds names it as its own door does."""

        for actor, door in ((CONTROLLER, CONTROLLER_INTERFACE), (SCHEDULER, JOB_INTERFACE)):
            inside = internal_principal(actor)
            with self.subTest(actor):
                self.assertEqual(inside.interface, INTERNAL_INTERFACE)
                self.assertEqual(Attribution(inside.actor, inside.interface).asker, Attribution(actor, door).asker)


class AgentNameTests(SimpleTestCase):
    """An agent reads by the name Pocket ID lists it by, which one named by its
    metadata document chose itself, so who acted is still decided by the
    verified ids."""

    DOCUMENT = "https://agent.example.com/oauth/client-metadata"
    REGISTERED = "example-agent"

    def test_a_client_reads_by_its_name_and_no_one_else_by_a_clients(self):
        machinery = Attribution(CONTROLLER, CONTROLLER_INTERFACE).asker
        for client in (self.DOCUMENT, self.REGISTERED):
            with self.subTest(client), _named({client: "Example Agent"}):
                self.assertEqual(Attribution(client, MCP_INTERFACE).asker, "Example Agent, over MCP")
                self.assertEqual(
                    Attribution("example-person", MCP_INTERFACE, through=client).asker,
                    "example-person, through Example Agent",
                )
                # A sentence stored with the verified id reads by the name too.
                self.assertEqual(
                    Attribution("example-person", MCP_INTERFACE, through=client).naming(f"through {client}, wants it"),
                    "through Example Agent, wants it",
                )
                # A person named like a client reads by their own name, and what is stored keeps the verified id.
                self.assertEqual(Attribution(client, WEB_INTERFACE).asker, f"{client}, on the web")
                self.assertEqual(Attribution(client, MCP_INTERFACE, stored=True).asker, f"{client}, over MCP")
        # So does one a person's own act names by the address it was verified as.
        with _named({self.DOCUMENT: "Example Agent"}):
            rule = Attribution("example-person", WEB_INTERFACE).naming(f"Rule for {self.DOCUMENT}")
            self.assertEqual(rule, "Rule for Example Agent")
        # An agent that names itself for its person, or for HQ's machinery, is read as neither.
        with _named({self.DOCUMENT: "example-person"}):
            self.assertEqual(
                Attribution("example-person", MCP_INTERFACE, through=self.DOCUMENT).asker,
                "example-person, through example-person",
            )
        with _named({self.DOCUMENT: machinery}):
            self.assertNotEqual(Attribution(self.DOCUMENT, MCP_INTERFACE).asker, machinery)
