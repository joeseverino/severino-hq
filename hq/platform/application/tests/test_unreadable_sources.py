"""An extension composing its siblings through the SDK reads a failing one as unreadable, and the rest as they are;
a rule's answer is findings, or its check raised."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase

from hq.platform.application.findings.steps import Do
from hq.platform.application.tables import Fact
from hq.platform.core.testing import operator

from .. import plugins
from ..card_items import Counted
from ..findings.derived import estate_findings
from ..findings.model import Finding, FindingRule
from ..plugin_testing import installed, providers_derived_again, raising, sibling
from ..plugins import PLUGIN_API_VERSION, PluginIntegration, PluginManifest
from ..security import cli_principal
from ..ui import DomainOverview

LOGGER = "severino.composition"
EVENT = "composition.source.unreadable"
GOOD_CARD = {"id": "example-good-1", "label": Counted(1, "Good reading", "Good readings"), "url": "/"}
GOOD_ITEM = Finding(
    rule="example-good",
    subject="",
    severity="serious",
    claim="Good source item",
    gist="Look into it.",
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

    def cards(self, failing):
        self.installed(PluginIntegration(dashboard=lambda: (GOOD_CARD,)), PluginIntegration(dashboard=failing))
        with self.assertLogs(LOGGER, "ERROR") as logs:
            sections = {section["id"]: section["cards"] for section in plugins.plugin_dashboard_sections()}
        self.assertLogsTheFailure(logs)
        self.assertEqual(sections["example.good"], (GOOD_CARD | {"label": "Good reading", "value": 1},))
        (unreadable,) = sections["example.broken"]
        return unreadable

    def overviews(self, failing):
        overview = DomainOverview("Example", "/example/", (Fact("Good reading", "1"),))
        self.installed(PluginIntegration(overview=lambda: overview), PluginIntegration(overview=failing))
        with self.assertLogs(LOGGER, "ERROR") as logs:
            overviews = plugins.plugin_overviews()
        self.assertLogsTheFailure(logs)
        self.assertEqual([(entry["id"], entry["overview"]) for entry in overviews], [("example.good", overview)])

    def test_a_sibling_that_raises_or_answers_what_cannot_be_drawn_is_one_unreadable_card(self):
        card = {**GOOD_CARD, "id": "example-broken-1"}
        plain = {**card, "label": "Good readings"}
        for name, failing in {
            "it raises": broken,
            "an unknown key": lambda: ({**card, "tint": "red"},),
            "a count beside a value": lambda: ({**card, "value": "Good"},),
            "a count given as a number": lambda: ({**plain, "value": 1},),
            "a count given as text": lambda: ({**plain, "value": "1"},),
            "one id twice": lambda: (card, card),
        }.items():
            with self.subTest(name):
                unreadable = self.cards(failing)
                self.assertEqual((unreadable["value"], unreadable["value"].tone), ("Unreadable", "attention"))

    def test_overviews_leave_out_a_sibling_that_raises_or_answers_another_shape_and_one_with_nothing(self):
        self.overviews(broken)
        self.overviews(lambda: {"description": "Example"})
        self.installed(PluginIntegration(), PluginIntegration(overview=lambda: None))
        self.assertEqual(plugins.plugin_overviews(), ())


def example_rule(name: str, detect) -> FindingRule:
    return replace(raising(name), detect=detect)


GOOD_RULE = raising("example-good", GOOD_ITEM)


class UnreadableRuleTests(TestCase):
    def test_a_rule_that_answers_something_other_than_a_finding_is_a_check_that_raised(self):
        stray = example_rule("example-stray", lambda _estate: (SimpleNamespace(status="urgent"),))
        with installed(sibling(identifier="example.stray", findings=(stray,))), self.assertRaises(TypeError) as raised:
            estate_findings(principal=cli_principal())

        self.assertIn("example-stray", str(raised.exception))

    def test_two_items_under_one_key_are_one_the_worst_and_the_rest_of_the_source_stays(self):
        # Two certificates for one name, read under one key: the queue knows an
        # item by its key, so it keeps the worse and says why the other went.
        later = Finding(
            rule="example-certificate",
            subject="",
            part="example.com",
            severity="attention",
            claim="Lapses in ten days",
            gist="Example.",
            steps=(Do("Look into it.", label="Look into it"),),
        )
        sooner = replace(later, severity="serious", claim="Lapsed")
        certificates = example_rule("example-certificate", lambda _estate: (later, sooner))
        with (
            installed(sibling(identifier="example.broken", findings=(GOOD_RULE, certificates))),
            self.assertLogs(LOGGER, "ERROR") as logs,
        ):
            gathered = plugins.plugin_attention_items("example.broken", reader=operator())

        self.assertEqual(sorted(row["label"] for row in gathered), ["Good source item", "Lapsed"])
        (record,) = logs.records
        self.assertIn("example.broken:finding:example-certificate::example.com", record.getMessage())


class KitNamesARefusedAnswerTests(TestCase):
    def test_the_kit_names_each_provider_whose_answer_the_host_refuses_and_no_other(self):
        good = {
            "dashboard": lambda: (GOOD_CARD,),
            "overview": lambda: DomainOverview("Example", "/example/", (Fact("Good reading", "1"),)),
            "findings": lambda: (GOOD_RULE,),
        }
        twice = example_rule("example-good", lambda _estate: (GOOD_ITEM, replace(GOOD_ITEM, claim="Said again")))
        for refused in (
            {},
            {"dashboard": lambda: ({**GOOD_CARD, "tint": "red"},), "overview": lambda: {"description": "Example"}},
            # Two items under one key.
            {"findings": lambda: (twice,)},
        ):
            with self.subTest(refused=sorted(refused)):
                manifest, contribution = sibling(identifier="example.malformed", name="Malformed")
                with installed((manifest, replace(contribution, **{**good, **refused}))):
                    found = providers_derived_again(manifest.id)
                self.assertEqual({line.partition(":")[0] for line in found}, set(refused))
