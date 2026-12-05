"""An extension composing its siblings through the SDK reads a failing one as unreadable, and the rest as they are."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase

from hq.platform.application.findings.steps import Do

from .. import plugins
from ..card_items import Counted, Kpi
from ..findings.model import Finding
from ..plugin_testing import installed, providers_derived_again, sibling
from ..plugins import PLUGIN_API_VERSION, PluginIntegration, PluginManifest
from ..ui import DomainOverview

LOGGER = "severino.composition"
EVENT = "composition.source.unreadable"
GOOD_CARD = {"id": "example-good-1", "label": Counted(1, "Good reading", "Good readings"), "url": "/"}
GOOD_ITEM = Finding(
    rule="example-good",
    subject="",
    severity="serious",
    claim="Good source item",
    explanation="Look into it.",
    steps=(Do("Look into it.", label="Look into it"),),
)


def broken():
    raise RuntimeError("stored readings no longer parse")


def manifest(name, **fields):
    return PluginManifest(
        id=f"example.{name}",
        name=f"Example {name}",
        version="1.0.0",
        distribution=f"example-{name}",
        source_repository="example/example-extensions",
        source_workflow=".github/workflows/admit-plugin.yml",
        api_version=PLUGIN_API_VERSION,
        integration_provider=f"example.{name}:integration",
        **fields,
    )


class UnreadableSiblingTests(SimpleTestCase):
    def installed(self, good, failing, **failing_fields):
        integrations = ((manifest("good"), good), (manifest("broken", **failing_fields), failing))
        patcher = mock.patch.object(plugins, "installed_integrations", return_value=integrations)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertLogsTheFailure(self, logs):
        (record,) = [record for record in logs.records if getattr(record, "event", None) == EVENT]
        self.assertIn("example.broken", record.getMessage())
        self.assertIsNotNone(record.exc_info)

    def attention(self, failing):
        self.installed(PluginIntegration(attention=lambda: (GOOD_ITEM,)), PluginIntegration(attention=failing))
        with self.assertLogs(LOGGER, "ERROR") as logs:
            gathered = plugins.plugin_attention_items()
        self.assertLogsTheFailure(logs)
        return {entry["source_id"]: entry["finding"] for entry in gathered}

    def cards(self, failing):
        self.installed(PluginIntegration(dashboard=lambda: (GOOD_CARD,)), PluginIntegration(dashboard=failing))
        with self.assertLogs(LOGGER, "ERROR") as logs:
            sections = {section["id"]: section["cards"] for section in plugins.plugin_dashboard_sections()}
        self.assertLogsTheFailure(logs)
        self.assertEqual(sections["example.good"], (GOOD_CARD | {"label": "Good reading", "value": 1},))
        (unreadable,) = sections["example.broken"]
        return unreadable

    def overviews(self, failing):
        overview = DomainOverview("Example", "/example/", (Kpi("Good reading", "1"),))
        self.installed(PluginIntegration(overview=lambda: overview), PluginIntegration(overview=failing))
        with self.assertLogs(LOGGER, "ERROR") as logs:
            overviews = plugins.plugin_overviews()
        self.assertLogsTheFailure(logs)
        self.assertEqual([(entry["id"], entry["overview"]) for entry in overviews], [("example.good", overview)])

    def test_attention_items_carry_an_unreadable_sibling_as_one_item(self):
        by_source = self.attention(broken)

        self.assertEqual(by_source["example.good"], GOOD_ITEM)
        self.assertEqual(by_source["example.broken"].severity, "attention")
        self.assertEqual(
            by_source["example.broken"].said, "Example broken: RuntimeError: stored readings no longer parse"
        )

    def test_one_sources_attention_asks_no_other_source(self):
        self.installed(PluginIntegration(attention=lambda: (GOOD_ITEM,)), PluginIntegration(attention=broken))

        with self.assertNoLogs(LOGGER, "ERROR"):
            gathered = plugins.plugin_attention_items("example.good")

        self.assertEqual([entry["finding"] for entry in gathered], [GOOD_ITEM])

    def test_an_item_with_a_status_outside_the_vocabulary_is_its_sources_failure(self):
        by_source = self.attention(lambda: (SimpleNamespace(status="urgent"),))

        self.assertEqual(by_source["example.good"], GOOD_ITEM)
        self.assertEqual(by_source["example.broken"].rule, plugins.UNREADABLE)

    def test_an_insight_in_place_of_a_finding_is_its_sources_failure(self):
        # A queue row starts as a finding, so a card of the dashboard's shape
        # is no answer to attention.
        from ..card_items import Insight

        by_source = self.attention(lambda: (Insight("serious", "Example", "Needs you", "1", "Body."),))

        self.assertEqual(by_source["example.good"], GOOD_ITEM)
        self.assertEqual(by_source["example.broken"].rule, plugins.UNREADABLE)

    def test_the_stand_in_is_gated_on_what_a_reader_of_its_extension_holds(self):
        self.installed(
            PluginIntegration(attention=lambda: (GOOD_ITEM,)),
            PluginIntegration(attention=broken),
            operator_capabilities=("example.broken.read",),
            mcp_read_capabilities=("example.broken.read",),
        )
        with self.assertLogs(LOGGER, "ERROR"):
            by_source = {entry["source_id"]: entry["finding"] for entry in plugins.plugin_attention_items()}

        self.assertEqual(by_source["example.broken"].read_capabilities, ("example.broken.read", "read_audit_log"))

    def test_two_items_under_one_key_are_one_the_worst_and_the_rest_of_the_source_stays(self):
        # Two certificates for one name, read under one key: the queue knows an
        # item by its key, so it keeps the worse and says why the other went.
        later = Finding(
            rule="certificate",
            subject="example.com",
            severity="attention",
            claim="Lapses in ten days",
            explanation="Example.",
            steps=(Do("Look into it.", label="Look into it"),),
        )
        sooner = replace(later, severity="serious", claim="Lapsed")
        other = Finding(
            rule="other",
            subject="",
            severity="attention",
            claim="Something else",
            explanation="Example.",
            steps=(Do("Look into it.", label="Look into it"),),
        )
        self.installed(PluginIntegration(), PluginIntegration(attention=lambda: (later, other, sooner)))

        with self.assertLogs(LOGGER, "ERROR") as logs:
            gathered = [entry["finding"] for entry in plugins.plugin_attention_items()]

        self.assertEqual(sorted(item.said for item in gathered), ["Lapsed", "Something else"])
        (record,) = logs.records
        self.assertIn("example.broken", record.getMessage())
        self.assertIn("example.broken:finding:certificate:example.com", record.getMessage())

    def test_dashboard_sections_carry_an_unreadable_sibling_as_one_card(self):
        unreadable = self.cards(broken)

        self.assertEqual(unreadable["value"], "Unreadable")
        self.assertEqual(unreadable["value"].tone, "attention")

    def test_a_card_the_host_cannot_draw_as_it_says_is_its_sources_failure(self):
        """An unknown key, a Counted beside a value, a count not given as a Counted, or one id twice."""

        card = {**GOOD_CARD, "id": "example-broken-1"}
        plain = {**card, "label": "Good readings"}
        cases = ({**card, "tint": "red"}, {**card, "value": "Good"}, {**plain, "value": 1}, {**plain, "value": "1"})
        for cards in (*((case,) for case in cases), (card, card)):
            with self.subTest(cards=cards):
                self.assertEqual(self.cards(lambda cards=cards: cards)["value"], "Unreadable")

    def test_overviews_leave_out_an_unreadable_sibling(self):
        self.overviews(broken)

    def test_an_overview_of_another_shape_is_its_sources_failure(self):
        self.overviews(lambda: {"description": "Example"})

    def test_an_overview_that_answers_nothing_is_no_section(self):
        self.installed(PluginIntegration(), PluginIntegration(overview=lambda: None))

        self.assertEqual(plugins.plugin_overviews(), ())


class KitNamesARefusedAnswerTests(TestCase):
    def test_the_kit_names_each_provider_whose_answer_the_host_refuses(self):
        manifest, contribution = sibling(identifier="example.malformed", name="Malformed")
        malformed = replace(
            contribution,
            attention=lambda: (SimpleNamespace(status="urgent"),),
            dashboard=lambda: ({**GOOD_CARD, "tint": "red"},),
            overview=lambda: {"description": "Example"},
        )

        with installed((manifest, malformed)):
            found = providers_derived_again(manifest.id)

        self.assertEqual({line.partition(":")[0] for line in found}, {"attention", "dashboard", "overview"})

    def test_the_kit_names_a_provider_giving_two_items_one_key(self):
        manifest, contribution = sibling(identifier="example.repeated", name="Repeated")
        repeated = replace(
            contribution, attention=lambda: (GOOD_ITEM, replace(GOOD_ITEM, claim="Good source item again"))
        )

        with installed((manifest, repeated)):
            found = providers_derived_again(manifest.id)

        self.assertEqual([line.partition(":")[0] for line in found], ["attention"])

    def test_the_kit_names_nothing_of_a_well_formed_provider(self):
        overview = DomainOverview("Example", "/example/", (Kpi("Good reading", "1"),))
        manifest, contribution = sibling(
            identifier="example.wellformed",
            name="Well formed",
            cards=(GOOD_CARD,),
            attention=(GOOD_ITEM,),
            overview=overview,
        )

        with installed((manifest, contribution)):
            self.assertEqual(providers_derived_again(manifest.id), [])
