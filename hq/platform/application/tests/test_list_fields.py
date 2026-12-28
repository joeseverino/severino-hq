"""What a read answers an agent. A list sends each item as its kind lists it:
the fields declared once on its ResourceSpec, the whole record a detail read
or ``fields`` away. The dashboard answers a page of Notifications, each item with
every command and address its page item carries, and without what only the
page reads; each other list the page shows, it names the resource that reads it."""

from typing import TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, tag

from hq.platform.application.automation_adoption import catch_up
from hq.platform.application.dashboard import operating_snapshot
from hq.platform.application.findings.model import Finding, Level
from hq.platform.application.findings.steps import Do
from hq.platform.application.plugin_testing import installed, offering, raising, sibling
from hq.platform.application.projection import page_of
from hq.platform.application.resources import (
    EmptyQuery,
    ResourceSpec,
    every_item,
    get_resource,
    list_resource,
    resource_registry,
)
from hq.platform.application.security import Principal, operator_capabilities
from hq.platform.application.tone import Tone
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.testing import MCP_READER

from ..dashboard_reads import NOTIFICATIONS_PAGE
from ..derivation_testing import frozen
from ..integration_specs import ListRead
from ..integrations import held_graph

READER = Principal("example-reader", "mcp", operator_capabilities())
# Where a page item says what to run or where to go.
ACTED_ON = frozenset({"url", "capability", "target", "summary", "detail", "action"})
# What the page alone reads: the revision a person sets an item aside at, the
# gate Notifications was filtered by, and the heading items group under, with what each says beneath it.
PAGE_ONLY = frozenset({"revision", "claim", "family", "in_family"})
# The page's parts the glance answers itself, beside its page of Notifications.
ANSWERED = frozenset({"generated_at", "cards", "unread", "notifications"})
# More than a page of Notifications, raised by an extension.
RAISED = tuple(
    Finding(
        rule="alpha",
        part=str(n),
        crossed=Level(Tone.SERIOUS),
        claim=f"Example {n} needs a person",
        gist="Body.",
        steps=(Do("Look at it.", label="Look at it"),),
    )
    for n in range(NOTIFICATIONS_PAGE + 2)
)


def _declaring():
    return {name: spec for name, spec in resource_registry().items() if spec.listing}


def _said(value, found=None):
    """Each value ``value`` holds under a key an agent acts on."""

    found = set() if found is None else found
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in ACTED_ON and isinstance(inner, str) and inner:
                found.add(inner)
            _said(inner, found)
    elif isinstance(value, list):
        for inner in value:
            _said(inner, found)
    return found


def _record(row):
    """Which record a list's row is: a project or content item by its slug, an
    event by what and when."""

    return row.get("slug") or row.get("label") or (row["title"], row["created_at"])


def _glance(principal=READER, query=None):
    return list_resource("dashboard", query, principal=principal)


@tag("walk")
class ReadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # The example estate, so each kind's list has items whose fields are read.
        with throwaway_media(), seeds.built("standard"):
            pass

    # The clock held still, so a standing's age (``asks.Standing.seconds``) reads the same in both reads.
    @frozen()
    def test_a_star_keeps_every_field(self):
        for name, spec in _declaring().items():
            page = list_resource(name, {}, principal=READER)
            whole = list_resource(name, {}, principal=READER, fields=["*"])
            with self.subTest(name=name):
                self.assertEqual(
                    [{key: item[key] for key in item if key in spec.listing.fields} for item in whole["items"]],
                    page["items"],
                )
                # A kind whose rows are not its records may list none by its identifier.
                if spec.detail and whole["items"] and spec.identifier in whole["items"][0]:
                    identifier = whole["items"][0][spec.identifier]
                    self.assertEqual(
                        get_resource(name, identifier, principal=READER, fields=["*"]),
                        get_resource(name, identifier, principal=READER),
                    )

    def test_each_item_keeps_what_an_agent_acts_on_and_leaves_the_pages_own_parts(self):
        page = {item["key"]: item for item in operating_snapshot(principal=READER)["notifications"]}
        self.assertTrue(all(item.keys() >= PAGE_ONLY for item in page.values()))
        agent = {item["key"]: item for item in _glance()["items"]}

        self.assertLessEqual(set(agent), set(page))
        self.assertTrue(any(item["presses"] for item in page.values()), "a press is read")
        for key, item in agent.items():
            with self.subTest(item=key):
                self.assertLessEqual(_said(page[key]), _said(item))
                self.assertEqual(set(item) & PAGE_ONLY, set())

    def test_each_list_it_leaves_out_is_named_by_the_resource_that_reads_its_records(self):
        # The adopted catalog the page's request reads, as each list reads it.
        catch_up()
        page = operating_snapshot(principal=READER)
        lists = _glance()["lists"]

        self.assertEqual(set(page) - ANSWERED, set(lists))
        self.assertTrue(any(page[part] for part in lists), "a list holds records")
        for part, call in lists.items():
            with self.subTest(part=part):
                items = every_item(call["resource"], principal=READER, query=call["filters"])
                self.assertLessEqual({_record(row) for row in page[part]}, {_record(item) for item in items})

    def test_a_queue_longer_than_a_page_is_answered_its_first_page_and_counted_whole(self):
        with installed(sibling(findings=(raising("alpha", *RAISED),))):
            notified = [item["title"] for item in operating_snapshot(principal=READER)["notifications"]]
            first = _glance()
            walked = [item["title"] for item in every_item("dashboard", principal=READER)]

        self.assertGreater(len(notified), NOTIFICATIONS_PAGE)
        self.assertEqual([item["title"] for item in first["items"]], notified[:NOTIFICATIONS_PAGE])
        self.assertEqual((first["total"], first["truncated"]), (len(notified), True))
        self.assertEqual(walked, notified)

    def test_a_caller_who_may_not_read_the_audit_log_is_not_pointed_at_it(self):
        answer = _glance(principal=MCP_READER)

        self.assertNotIn("recent_activity", answer["lists"])
        self.assertTrue(any("recent_activity" in said for said in answer["unread"]))


class _ExampleRecord(TypedDict):
    name: str


def _rows(**_):
    return page_of([])


class ListFieldRegistrationTests(SimpleTestCase):
    def test_fields_repeated_or_dotted_are_refused(self):
        for fields in (("name", "name"), ("parts.name",), ("",)):
            listing = ListRead(_rows, EmptyQuery, _ExampleRecord, fields=fields)
            invalid = ResourceSpec("example.records", "Records", "Example records.", "example.read", listing=listing)
            with (
                self.subTest(fields=fields),
                offering(resources=(invalid,)),
                self.assertRaises(ImproperlyConfigured),
            ):
                held_graph()
