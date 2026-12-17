"""The attachable action queue reads the queue's own list declaration, so it
sends what the queue's list read sends, every page of it; the machine API's
page of the queue is its own, larger than the one the MCP tools answer."""

from django.test import TestCase

from hq.platform.application.action_items import set_aside
from hq.platform.application.dashboard import readable_queue
from hq.platform.application.dashboard_reads import ACTION_ITEMS_PAGE
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.steps import Do
from hq.platform.application.plugin_testing import installed, raising, sibling
from hq.platform.application.projection import projection_scope
from hq.platform.application.resources import BoundedQuery, list_resource, resource_registry
from hq.platform.application.security import Capability, Principal, web_principal
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import operator

from .. import resources

OPERATOR = Principal("example-operator", "mcp", frozenset(Capability))
# The page a list read answers when no limit is sent, as the machine API reads it.
LIST_PAGE = BoundedQuery.model_fields["limit"].default
# More than a page of the queue, as either door reads it, raised by an extension.
RAISED = tuple(
    Finding(
        rule="alpha",
        subject="",
        part=str(n),
        severity="serious",
        claim=f"Example {n} needs you",
        gist="Body.",
        steps=(Do("Look into it.", label="Look into it"),),
    )
    for n in range(max(LIST_PAGE, ACTION_ITEMS_PAGE) + 2)
)


class QueueResourceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("standard"):
            pass

    def test_the_queue_resource_reads_the_kinds_declaration(self):
        attached = resources.read("hq://action_items", OPERATOR)

        first = list_resource("action_items", None, principal=OPERATOR)
        self.assertEqual(attached["items"][: first["count"]], first["items"])
        self.assertTrue(attached["items"])
        self.assertEqual(
            {key for item in attached["items"] for key in item}, set(resource_registry()["action_items"].listing.fields)
        )

    def test_an_item_its_person_dismissed_reads_as_dismissed(self):
        person = operator()
        principal = web_principal(person)
        with projection_scope():
            queue = readable_queue(principal)
        first, second, *_ = queue
        set_aside(person, [first["key"]], aside=True, current=queue)

        for name in ("action_items", "dashboard"):
            with self.subTest(name):
                read = list_resource(name, {"limit": 2}, principal=principal, fields=["key", "dismissed"])
                self.assertEqual(
                    [(item["key"], item["dismissed"]) for item in read["items"]],
                    [(first["key"], True), (second["key"], False)],
                )

    def test_a_queue_longer_than_a_page_is_attached_whole(self):
        with installed(sibling(findings=(raising("alpha", *RAISED),))):
            attached = resources.read("hq://action_items", OPERATOR)
            first = list_resource("action_items", None, principal=OPERATOR)

        self.assertTrue(first["truncated"])
        self.assertEqual((attached["count"], attached["truncated"]), (first["total"], False))

    def test_the_machine_apis_page_of_the_queue_is_more_than_the_mcp_tools(self):
        with installed(sibling(findings=(raising("alpha", *RAISED),))):
            first = list_resource("action_items", None, principal=OPERATOR)

        self.assertEqual(first["count"], LIST_PAGE)
        self.assertGreater(first["count"], ACTION_ITEMS_PAGE)
