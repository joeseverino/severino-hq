"""A write to a record that exists sets the fields its caller sent, and every
field left out keeps what the record holds; a new record takes its defaults.
Every command that writes to a record it targets is told which fields its
caller sent, says what it keeps, and so requires none of them."""

from decimal import Decimal

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.platform.core.testing import SignedInTestCase, operator

from ..capabilities import capability_registry, execute_capability
from ..command_routes import command_url
from ..domains import host_records
from ..integration_specs import SENT_KEYWORD, capability_schema, command_schema
from ..plugin_testing import form_keyed
from ..records.commands import KEPT
from ..security import OPERATOR_CAPABILITIES, Principal

OPERATOR = Principal("operator", "cli", OPERATOR_CAPABILITIES)


def _run(name, payload, target=None):
    result = execute_capability(name, payload, principal=OPERATOR, target=target)
    assert result["ok"], result
    return result


class AnUpdateKeepsWhatItWasNotSentTests(TestCase):
    def test_a_field_sent_is_set_even_to_its_default(self):
        _run("asset.create", {"item_name": "Example box", "slug": "example-box", "business_use_percentage": 40})

        _run("asset.update", {"business_use_percentage": 100}, target="example-box")

        self.assertEqual(Asset.objects.get(slug="example-box").business_use_percentage, 100)

    def test_a_rule_across_two_fields_reads_the_entry_as_the_update_leaves_it(self):
        weekly = _run(
            "calendar.entry.create",
            {"title": "Example review", "starts_on": "2026-07-01", "repeat": "weekly", "weekdays": [0, 3]},
        )["entry"]["uid"]
        once = _run("calendar.entry.create", {"title": "Example launch", "starts_on": "2026-07-01"})["entry"]["uid"]

        for payload, target in (({"repeat": "daily"}, weekly), ({"repeat_until": "2026-08-01"}, once)):
            with self.subTest(payload):
                result = execute_capability("calendar.entry.update", payload, principal=OPERATOR, target=target)

                self.assertFalse(result["ok"], result)
        self.assertEqual(
            sorted(Entry.objects.values_list("repeat", "weekdays", "repeat_until")),
            [("", "", None), ("weekly", "0,3", None)],
        )
        _run("calendar.entry.update", {"repeat": "daily", "weekdays": []}, target=weekly)
        self.assertEqual(Entry.objects.get(uid=weekly).repeat, "daily")


class TheWebFormsWriteEveryFieldTests(SignedInTestCase):
    """A record's web form posts every field it shows, so a field left blank there is cleared."""

    def test_an_asset_form_clears_a_blank_field_and_sets_the_rest(self):
        Asset.objects.create(item_name="Example box", slug="example-box", notes="Old.", business_use_percentage=40)

        response = self.client.post(
            reverse("assets:edit", args=["example-box"]),
            form_keyed(
                {
                    "item_name": "Example box",
                    "slug": "example-box",
                    "category": "other",
                    "total_cost": "0.00",
                    "business_use_percentage": "100",
                    "status": "active",
                    "notes": "",
                }
            ),
        )

        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors
        )
        asset = Asset.objects.get(slug="example-box")
        self.assertEqual((asset.notes, asset.business_use_percentage), ("", 100))


class TheCommandFormKeepsWhatIsLeftBlankTests(TestCase):
    """The generic command form posts every field it shows; a blank one an
    update may be sent without is left out, so the record keeps it."""

    def test_an_asset_update_form_filled_with_only_its_cost_changes_only_its_cost(self):
        operator(self.client)
        Asset.objects.create(item_name="Example box", slug="example-box", notes="Kept.", vendor="Example Supply")

        response = self.client.post(
            command_url("asset.update"),
            form_keyed({"__target": "example-box", "total_cost": "12.00", "item_name": "", "notes": "", "vendor": ""}),
        )

        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        asset = Asset.objects.get(slug="example-box")
        self.assertEqual(
            (asset.total_cost, asset.item_name, asset.notes, asset.vendor),
            (Decimal("12.00"), "Example box", "Kept.", "Example Supply"),
        )


class EveryUpdateIsToldWhatWasSentTests(SimpleTestCase):
    def test_every_targeted_write_that_shares_its_fields_with_a_create_is_told_and_says_what_it_keeps(self):
        registry = capability_registry()
        # A command with no fields has nothing to reset, whatever else takes it.
        creating = {
            spec.command_type
            for spec in registry
            if not spec.target and command_schema(spec.command_type).get("properties")
        }
        updates = {f"{records.noun}.update" for records in host_records()}
        sharing = {spec.name for spec in registry if spec.command_type in creating and spec.effect.changes}
        self.assertIn("calendar.entry.update", sharing)
        for spec in registry:
            if not spec.target:
                continue
            with self.subTest(spec.name):
                told = SENT_KEYWORD in spec.takes
                if spec.name in updates | sharing:
                    self.assertTrue(told, "it would reset what it was not sent")
                self.assertEqual(spec.keeps is not None, told, "it needs a field it could keep")
                if spec.keeps is not None:
                    schema = capability_schema(spec)
                    self.assertEqual(schema["description"], KEPT)
                    self.assertLessEqual(set(schema.get("required", ())), spec.keeps.always_sent)
                    self.assertFalse([name for name, field in schema["properties"].items() if "default" in field])
