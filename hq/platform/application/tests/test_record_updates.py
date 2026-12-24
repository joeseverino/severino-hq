"""A write to a record that exists sets the fields its caller sent, and every
field left out keeps what the record holds; a new record takes its defaults.
Every command that writes to a record it targets is told which fields its
caller sent, says what it keeps, and so requires none of them."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.projects.models import Project
from hq.platform.core.testing import SignedInTestCase

from ..capabilities import capability_registry, execute_capability
from ..command_routes import command_url
from ..domains import host_records
from ..integration_specs import SENT_KEYWORD, capability_schema, command_schema
from ..markup_testing import select
from ..plugin_testing import form_keyed
from ..records.commands import KEPT
from ..security import OPERATOR_CAPABILITIES, Principal

DRAWN_FIELD = "__drawn_holding"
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


class ABlankClearsOnlyWhatItsReaderSawTests(SignedInTestCase):
    """A field left blank clears the value its form was drawn holding, and one
    drawn blank writes nothing over what the record holds."""

    def _posted(self, url: str, **sent: str):
        """The form at ``url`` sent as its page drew it, but for ``sent``."""

        page = self.client.get(url)
        form = page.context["form"]
        drawn = {field.html_name: field.value() for field in form if field.value() not in (None, False)}
        held = {field.attrs["name"]: field.attrs["value"] for field in select(page, "name", DRAWN_FIELD)}
        return lambda: self.client.post(url, form_keyed({**drawn, **held, **sent}))

    def test_a_blank_clears_what_its_page_drew_and_keeps_what_it_did_not(self):
        project = Project.objects.create(name="Example", slug="example")
        stored = Project.objects.filter(pk=project.pk)
        edit, command = reverse("projects:edit", args=["example"]), command_url("project.update", "example")
        for url, drawn, since, kept in (
            (edit, "Old.", "Old.", ""),
            (edit, "", "Filled since.", "Filled since."),
            # The command's own page opens this field blank whatever the record holds.
            (command, "Old.", "Old.", "Old."),
        ):
            with self.subTest(url=url, drawn=drawn):
                stored.update(description=drawn)
                send = self._posted(url, description="")
                stored.update(description=since)

                self.assertEqual(send().status_code, 302)
                self.assertEqual(stored.get().description, kept)

    def test_a_form_refused_and_sent_again_still_clears_what_it_first_drew(self):
        Project.objects.create(name="Example", slug="example", description="Old.")
        url = reverse("projects:edit", args=["example"])

        refused = self._posted(url, description="", name="")()
        (held,) = select(refused, "name", DRAWN_FIELD)

        self.assertEqual(refused.status_code, 400)
        self.assertIn("description", held.attrs["value"].split())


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
