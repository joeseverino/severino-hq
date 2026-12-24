"""Contract tests for HQ's shared read-resource registry."""

from typing import Any, NotRequired, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from hq.domains.projects.models import Project
from hq.platform.application.contracts import Closed
from hq.platform.application.projection import page_of
from hq.platform.core.testing import NOBODY, OPERATOR, READER, declare, managing_everything

from ..command_center import command_center
from ..integration_specs import DetailRead, ListRead, StoredRead
from ..integrations import held_graph
from ..plugin_testing import offering
from ..record_errors import RecordNotFound
from ..records.saves import row
from ..resources import (
    BoundedQuery,
    EmptyQuery,
    HeldText,
    InvalidResourceInput,
    ResourceSpec,
    get_resource,
    list_resource,
)
from ..search_contracts import SearchDefinition
from ..security import AuthorizationError, Capability

# Distinctive enough that finding it in a message can only mean it was echoed.
SENT = "sent-by-the-caller-7f3a"


class ResourceExecutionTests(TestCase):
    def test_command_center_derives_links_and_operations_from_the_registries(self):
        managing_everything()
        outcome = command_center("certificate.renew", principal=OPERATOR)
        renewal = next(item for item in outcome["commands"] if item.name == "certificate.renew")

        # A workflow step's press opens only from an instance, so search leads where its steps are pressed.
        self.assertEqual((renewal.url, renewal.destination_label), (reverse("action_items"), "Needs you"))
        self.assertEqual(renewal.badges, ("Changes a live system",))

    def test_command_center_offers_no_page_whose_route_leads_nowhere(self):
        plugin = ResourceSpec(
            "example.records",
            "Example records",
            "Synthetic plugin records.",
            Capability.READ,
            listing=ListRead(lambda: page_of([]), EmptyQuery, _ExampleRecord),
            web_route="missing:list",
        )
        with offering(resources=(plugin,)):
            outcome = command_center("example.records", principal=OPERATOR)

        self.assertEqual(outcome["pages"], ())

    def test_command_center_omits_things_the_principal_cannot_use(self):
        held = command_center("", principal=OPERATOR)
        refused = command_center("", principal=NOBODY)

        self.assertTrue(all(held[group] for group in ("pages", "commands", "connections", "views")))
        self.assertEqual(refused, dict.fromkeys(held, ()))

    def test_infrastructure_kinds_filter_before_the_shared_page_bound(self):
        # Rows of other kinds come first, so a bound taken before the filter
        # would leave nothing to filter.
        declare("zone", "cloudflare.zone")
        declare("other-zone", "cloudflare.zone")
        declare("device", "tailscale.device")
        declare("policy", "tailscale.policy")

        listed = list_resource(
            "infrastructure",
            {"kinds": "tailscale.device,tailscale.policy", "limit": 2},
            principal=READER,
        )

        self.assertEqual({item["key"] for item in listed["items"]}, {"device", "policy"})

    def test_authorization_comes_before_selection(self):
        project = Project.objects.create(name="Unread")

        for read in (
            lambda: get_resource("projects", project.slug, principal=NOBODY, fields=["no-such-key"]),
            lambda: list_resource("projects", {}, principal=NOBODY, fields=["no-such-key"]),
        ):
            with self.subTest(read=read), self.assertRaises(AuthorizationError):
                read()


class _ExampleRecord(TypedDict):
    name: str
    state: NotRequired[str]
    trace: NotRequired[None]
    items: NotRequired[list[dict[str, Any]]]


def _nested(_identifier) -> _ExampleRecord:
    return {
        "name": "example",
        "state": "good",
        "trace": None,
        "items": [
            {"name": "one", "head": {"sha": "a", "message": "m"}, "tags": ["x"]},
            {"name": "two", "head": {"sha": "b", "message": "n"}, "extra": 1},
        ],
    }


NESTED = ResourceSpec(
    "example.nested",
    "Nested",
    "Synthetic records with collections inside.",
    Capability.READ,
    listing=ListRead(lambda: page_of([_nested(None), {"name": "flat"}]), EmptyQuery, _ExampleRecord),
    detail=DetailRead(_nested),
    identifier="name",
)


class FieldMaskTests(TestCase):
    def setUp(self):
        self.enterContext(offering(resources=(NESTED,)))

    def get(self, *fields):
        return get_resource("example.nested", "example", principal=READER, fields=list(fields))

    def refusal(self, *fields):
        with self.assertRaises(InvalidResourceInput) as refused:
            self.get(*fields)
        return refused.exception.reason

    def test_a_path_through_a_list_cuts_every_element_and_shared_prefixes_merge(self):
        self.assertEqual(
            self.get("name", "items.name", "items.head.sha"),
            {
                "name": "example",
                "items": [{"name": "one", "head": {"sha": "a"}}, {"name": "two", "head": {"sha": "b"}}],
            },
        )

    def test_a_whole_value_wins_over_a_path_into_it(self):
        whole = self.get("items")
        self.assertEqual(self.get("items.name", "items"), whole)
        self.assertEqual(self.get("items", "items.name"), whole)

    def test_a_name_any_element_carries_is_valid_and_a_null_stays_null(self):
        self.assertEqual(self.get("items.extra", "trace.anything"), {"trace": None, "items": [{}, {"extra": 1}]})

    def test_an_unknown_segment_is_refused_with_the_names_at_its_depth(self):
        reason = self.refusal("name", "items.head.shaa")

        self.assertIn("fields[1] must be one of", reason)
        self.assertIn("sha, message", reason)
        self.assertNotIn("tags", reason)

    def test_a_path_into_a_scalar_or_a_list_of_scalars_is_refused(self):
        for path, where in (("state.x", "fields[0].state"), ("items.tags.x", "fields[0].items.tags")):
            with self.subTest(path):
                self.assertIn(f"{where} must be a valid dictionary", self.refusal(path))

    def test_a_malformed_path_is_refused(self):
        for path in ("items.", ".name", "items..name"):
            with self.subTest(path):
                self.assertIn("fields[0]", self.refusal(path))
        # A mask naming nothing is no mask at all.
        self.refusal()

    def test_on_a_list_a_path_is_read_in_each_item(self):
        listed = list_resource("example.nested", {}, principal=READER, fields=["name", "items.name"])

        self.assertEqual(listed["count"], 2)
        self.assertEqual(
            listed["items"], [{"name": "example", "items": [{"name": "one"}, {"name": "two"}]}, {"name": "flat"}]
        )


class _CostlyRecord(TypedDict):
    name: str
    cost: int


class _Costly:
    """A record whose fields past its name are each derived, counted as they are."""

    derived: list[str] = []

    def __init__(self, name):
        self.name = name

    @property
    def cost(self):
        self.derived.append("cost")
        return 1


def _costly_row(name) -> _CostlyRecord:
    return row(_Costly(name), _CostlyRecord)


COSTLY = ResourceSpec(
    "example.costly",
    "Costly",
    "Synthetic records whose fields cost a derivation each.",
    Capability.READ,
    listing=ListRead(lambda: page_of([_costly_row("one"), _costly_row("two")]), EmptyQuery, _CostlyRecord),
    detail=DetailRead(_costly_row),
    identifier="name",
)


class MaskedDerivationTests(TestCase):
    """A read derives only the fields its answer keeps, for every resource."""

    def setUp(self):
        self.enterContext(offering(resources=(COSTLY,)))
        _Costly.derived = []

    def test_a_masked_read_derives_only_what_it_answers_and_a_whole_read_everything(self):
        self.assertEqual(get_resource("example.costly", "one", principal=READER, fields=["name"]), {"name": "one"})
        listed = list_resource("example.costly", {}, principal=READER, fields=["name"])
        self.assertEqual(listed["items"], [{"name": "one"}, {"name": "two"}])
        self.assertEqual(_Costly.derived, [])

        whole = get_resource("example.costly", "one", principal=READER)
        self.assertEqual(whole, {"name": "one", "cost": 1})
        self.assertEqual(_Costly.derived, ["cost"])


class ResourceRegistrationTests(SimpleTestCase):
    def test_a_query_that_declares_fields_fails_at_registry_construction(self):
        from pydantic import Field

        class Named(Closed):
            fields: str = ""

        class Aliased(Closed):
            keys: str = Field("", alias="fields")

        for query in (Named, Aliased):
            spec = ResourceSpec(
                "example.records",
                "Records",
                "A query that takes the selection's name.",
                Capability.READ,
                listing=ListRead(lambda **_: page_of([]), query, _ExampleRecord),
            )
            with (
                self.subTest(query=query.__name__),
                offering(resources=(spec,)),
                self.assertRaisesRegex(ImproperlyConfigured, "may not declare 'fields'"),
            ):
                held_graph()

    def test_a_query_open_to_any_filter_fails_at_registry_construction(self):
        from pydantic import BaseModel

        class Open(BaseModel):
            status: str = ""

        spec = ResourceSpec(
            "example.records",
            "Records",
            "A query that drops a filter it does not declare.",
            Capability.READ,
            listing=ListRead(lambda **_: page_of([]), Open, _ExampleRecord),
        )
        with (
            offering(resources=(spec,)),
            self.assertRaisesRegex(ImproperlyConfigured, "must refuse a filter it does not declare"),
        ):
            held_graph()

    def test_a_read_that_could_not_answer_is_refused_as_it_is_declared(self):
        def named(project) -> _ExampleRecord:
            return {"name": project.name}

        class Texted(BoundedQuery):
            query: HeldText = ""

        read = ListRead(StoredRead(Project, named, "slug"), Texted)
        self.assertIs(read.item, _ExampleRecord)
        for why, make in (
            ("is not unique", lambda: StoredRead(Project, named, "status")),
            ("says none", lambda: ListRead(StoredRead(Project, lambda project: {}, "slug"))),
            (
                "declarations derive",
                lambda: ResourceSpec(
                    "example.records",
                    "Records",
                    "A searched kind whose reader would find the text itself.",
                    Capability.READ,
                    listing=read,
                    search=SearchDefinition.of(Project, "slug", ("notes",)),
                ),
            ),
        ):
            with self.subTest(why), self.assertRaisesRegex(ValueError, why):
                make()

    def test_nested_django_namespaces_are_valid_web_routes(self):
        nested = ResourceSpec(
            "example.records",
            "Records",
            "A nested plugin route.",
            Capability.READ,
            listing=ListRead(lambda: page_of([]), EmptyQuery, _ExampleRecord),
            web_route="example:records:list",
        )
        with offering(resources=(nested,)):
            self.assertIn(nested, held_graph().resources.values())


class TailnetDeviceKeyTests(TestCase):
    """A machine and its tailnet device must not compete for one key. Keyed on
    the same bare device name, the second declaration adopted would be filed as
    `<name>-2`: a suffix recording arrival order on an estate where the name is
    what everything else joins on.
    """

    def test_it_does_not_collide_with_the_machine_of_the_same_name(self):
        from hq.platform.application.infrastructure import suggest_key

        self.assertEqual(suggest_key("machine", {"name": "box"}), "box")
        declare("box", "machine", {"name": "box"})

        self.assertEqual(suggest_key("tailscale.device", {"name": "box"}), "box-tailnet")


class MissingRecordReadTests(TestCase):
    def test_every_host_resource_answers_a_missing_record_as_not_found(self):
        cases = {
            "infrastructure": SENT,
            "services": f"not a host {SENT}",
            "machines": SENT,
            "containers": f"{SENT}:{SENT}",
            "upgrades": f"{SENT}:{SENT}",
            "domains": f"{SENT}.example",
            "relationships": f"machine:{SENT}",
            "service.paths": f"not a host {SENT}",
            "readings": SENT,
            "credentials": SENT,
            "connections": SENT,
            "contact.submissions": 7_340_219,
        }
        for name, identifier in cases.items():
            with self.subTest(name):
                with self.assertRaises(RecordNotFound) as refused:
                    get_resource(name, identifier, principal=OPERATOR, strict=False)
                self.assertNotIn(SENT, str(refused.exception))
                self.assertNotIn(str(identifier), str(refused.exception))
