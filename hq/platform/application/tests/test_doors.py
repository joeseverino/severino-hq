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

    def named(self, name, *args, **kwargs):
        names = {self.DOCUMENT: name, self.REGISTERED: name}
        with mock.patch("hq.platform.application.doors.client_names", return_value=names):
            return Attribution(*args, **kwargs).asker

    def test_an_agent_reads_by_its_name_alone_and_for_a_person(self):
        for client in (self.DOCUMENT, self.REGISTERED):
            with self.subTest(client):
                self.assertEqual(self.named("Example Agent", client, MCP_INTERFACE), "Example Agent, over MCP")
                self.assertEqual(
                    self.named("Example Agent", "joe", MCP_INTERFACE, through=client), "joe, through Example Agent"
                )

    def test_a_person_named_like_a_client_reads_by_their_own_name(self):
        self.assertEqual(self.named("Example Agent", self.REGISTERED, WEB_INTERFACE), f"{self.REGISTERED}, on the web")

    def test_an_agent_named_after_its_person_still_reads_as_acting_through_itself(self):
        self.assertEqual(self.named("joe", "joe", MCP_INTERFACE, through=self.DOCUMENT), "joe, through joe")

    def test_an_agent_named_like_hqs_machinery_is_not_read_as_it(self):
        machinery = Attribution(CONTROLLER, CONTROLLER_INTERFACE).asker

        self.assertNotEqual(self.named(machinery, self.DOCUMENT, MCP_INTERFACE), machinery)

    def test_a_stored_sentence_keeps_the_verified_client(self):
        self.assertEqual(
            self.named("Example Agent", self.DOCUMENT, MCP_INTERFACE, stored=True), f"{self.DOCUMENT}, over MCP"
        )
