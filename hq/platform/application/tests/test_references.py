"""A record names a thing in HQ one way, and the thing lists what names it."""

from datetime import date
from decimal import Decimal
from itertools import permutations
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import models
from django.test import TestCase
from django.test.utils import isolate_apps
from django.urls import reverse

from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.domains.receipts.models import Receipt
from hq.platform.application.markup_testing import all_elements, elements, hrefs, text, texts
from hq.platform.core import testing
from hq.platform.core.testing import operator

from .. import command_targets, references
from ..findings import derived, rules
from ..findings.model import Finding, FindingEstate, FindingRule, Level
from ..findings.steps import Do, Yours
from ..references import Referable, Reference, ReferenceField, Target
from ..security import Principal, internal_principal
from ..tone import Tone
from ..topology_model import Topology


def a_machine(name: str = "lab-1") -> None:
    testing.connection(
        "portainer",
        "a-portainer",
        controller_id="a-controller",
        endpoint="https://portainer.example.com",
        reaches=[name],
    )


def picker(page) -> dict[str, list[tuple[str, str]]]:
    """A reference picker's choices by group, each as its value and the words shown."""

    found: dict[str, list[tuple[str, str]]] = {}
    for option in elements(page, "option"):
        group = next((outer.attrs.get("label", "") for outer in option.ancestors if outer.tag == "optgroup"), "")
        found.setdefault(group, []).append((option.attrs.get("value", ""), option.words))
    return found


def fact(page, term: str) -> tuple[str, list]:
    """What a definition list says for ``term``, and the links in it."""

    page_elements = all_elements(page)
    for index, element in enumerate(page_elements):
        if element.tag == "dt" and element.words == term:
            definition = next(later for later in page_elements[index + 1 :] if later.tag == "dd")
            linked = [
                inner
                for inner in page_elements
                if inner.tag == "a" and any(outer is definition for outer in inner.ancestors)
            ]
            return definition.words, linked
    raise AssertionError(f"No {term!r} on the page.")


def an_expense(**fields) -> Expense:
    said = {"vendor": "Example Registrar", "item": "Renewal", **fields}
    return Expense.objects.create(date=date(2026, 3, 1), total_cost=Decimal("12.00"), **said)


class ReferenceTextTests(TestCase):
    def test_text_is_a_reference_only_with_a_kind_and_an_identity(self):
        for value, read in (
            ("machine:lab-1", Reference("machine", "lab-1")),
            # An identity keeps its own colons.
            ("resource:tls:example", Reference("resource", "tls:example")),
            *((value, None) for value in ("", "lab-1", "machine:", ":lab-1", None)),
        ):
            with self.subTest(value=value):
                self.assertEqual(Reference.parse(value), read)
                self.assertEqual(str(read) if read else value, value)

    def test_a_person_names_a_kind_by_its_noun_and_other_text_is_kept_as_written(self):
        for written, kept in (
            ("domain:example.com", "zone:example.com"),
            ("asset:a-router", "asset:a-router"),
            (" the router ", "the router"),
        ):
            with self.subTest(written=written):
                self.assertEqual(references.authored(written, principal=internal_principal("test")), kept)


class ReferenceFieldTests(TestCase):
    @isolate_apps("hq.domains.assets")
    def test_a_reference_without_its_name_column_fails_the_system_check(self):
        class Lonely(models.Model):  # noqa: DJ008 - stored state, never shown by name
            about = ReferenceField()

            class Meta:
                app_label = "assets"

        self.assertEqual(
            [error.id for error in Lonely._meta.get_field("about").check()],
            ["hq.references.E001", "hq.references.E002"],
        )

    def test_a_stored_reference_keeps_the_name_of_what_it_named_after_that_has_gone(self):
        project = Project.objects.create(name="An Example Project", slug="an-example")
        entry = Entry(title="Review", starts_on=date(2026, 3, 1), about="project:an-example")
        entry.full_clean()
        self.assertEqual(entry.about_name, "An Example Project")
        entry.save()

        project.delete()
        entry.title = "Review again"
        entry.full_clean()
        self.assertEqual((entry.about, entry.about_name), ("project:an-example", "An Example Project"))

        entry.about = ""
        entry.full_clean()
        entry.save()
        self.assertEqual(entry.about_name, "")

    def test_a_new_reference_to_nothing_or_of_a_kind_the_column_does_not_take_is_refused(self):
        Project.objects.create(name="An Example Project", slug="an-example")
        for field, row in (
            ("about", Entry(title="Review", starts_on=date(2026, 3, 1), about="project:missing")),
            ("infrastructure", Asset(item_name="A router", infrastructure="project:an-example")),
        ):
            with self.subTest(field), self.assertRaises(ValidationError) as raised:
                row.full_clean()
            self.assertIn(field, raised.exception.message_dict)


class ResolveTests(TestCase):
    def test_a_reference_resolves_to_its_name_and_page_or_to_the_words_kept_of_it(self):
        a_machine()
        Asset.objects.create(item_name="A router", slug="a-router")
        expense = an_expense()
        cases = {
            ("asset:a-router", ""): ("Asset", "A router", reverse("assets:detail", args=["a-router"])),
            ("machine:lab-1", ""): ("Machine", "lab-1", reverse("control_plane:machine", kwargs={"name": "lab-1"})),
            (f"expense:{expense.pk}", ""): (
                "Expense",
                "Example Registrar\xa0· Renewal",
                expense.get_absolute_url(),
            ),
            # What names nothing is its stored name, and no page.
            ("machine:lab-9", "The old server"): ("Machine", "The old server", ""),
            ("expense:not-a-number", "An expense"): ("Expense", "An expense", ""),
            ("the router", ""): ("Not in HQ", "the router", ""),
        }

        *links, nothing = references.resolve_many([*cases, ("", "")], principal=internal_principal("test"))

        self.assertIsNone(nothing)
        for (named, expected), link in zip(cases.items(), links, strict=True):
            with self.subTest(named=named):
                self.assertEqual((link.kind_label, link.label, link.url), expected)


class GuardedKindTests(TestCase):
    """A model may ask a capability of whoever its rows are named to."""

    def setUp(self):
        Project.objects.create(name="An Example Account", slug="an-account")
        guarded = Target(
            "example.account",
            Project,
            Referable(key="slug", shows=("name",), role="account", requires="example.read"),
        )
        patched = mock.patch.object(references, "targets", lambda: {"example.account": guarded})
        patched.start()
        self.addCleanup(patched.stop)
        self.reader = Principal("a reader", "web", frozenset({"read", "example.read"}))
        self.stranger = Principal("a stranger", "web", frozenset({"read"}))
        self.field = Expense._meta.get_field("paid_from")

    def test_a_viewer_without_the_capability_is_told_nothing(self):
        self.assertIsNone(
            references.resolve("example.account:an-account", "An Example Account", principal=self.stranger)
        )
        self.assertEqual(
            references.resolve("example.account:an-account", principal=self.reader).label, "An Example Account"
        )

    def test_the_picker_offers_a_role_only_to_who_may_read_it(self):
        offered = references.choices(self.field, principal=self.reader)
        withheld = references.choices(self.field, principal=self.stranger)

        self.assertEqual(offered[1], ("Projects", [("example.account:an-account", "An Example Account")]))
        self.assertEqual(withheld, [("", "Nothing")])

    def test_a_row_naming_what_the_reader_may_not_see_is_reported_only_to_who_may(self):
        an_expense(paid_from="example.account:gone", paid_from_name="A closed account")

        self.assertEqual(references.naming_nothing(Expense, principal=self.stranger), ())
        self.assertEqual(len(references.naming_nothing(Expense, principal=self.reader)), 1)

    def test_a_finding_about_a_record_is_told_only_to_who_may_see_it(self):
        about = Reference("example.account", "an-account")
        rule = FindingRule(
            "example-about-a-record",
            "Example accounts",
            (Level(Tone.ATTENTION, "an account is closed"),),
            lambda _estate: (Finding(claim="Closed", about=about),),
            remedy=Yours(Do("Reopen it.", label="Reopen")),
        )

        def told(principal: Principal) -> tuple[Finding, ...]:
            empty = Topology(nodes=(), edges=())
            return rules.ran(rule, FindingEstate(empty, {}, {}, frozenset(), frozenset(), {}, {}, principal=principal))

        self.assertEqual(told(self.stranger), ())
        (found,) = told(self.reader)
        self.assertEqual(
            (found.said, found.subject_link.url if found.subject_link else ""),
            ("An Example Account: Closed", "/projects/an-account/"),
        )
        self.assertIn("example.read", derived.read_gate(found, None) or ())

    def test_a_finding_is_about_a_record_only_of_a_kind_that_can_be_named(self):
        with self.assertRaises(ValueError):
            Finding(rule="example", claim="Closed", about=Reference("machine", "lab-1"))


class PickerTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, email="operator@example.com")

    def test_a_form_offers_what_its_column_takes_grouped_by_what_each_is(self):
        a_machine()
        Project.objects.create(name="An Example Project", slug="an-example")
        Asset.objects.create(item_name="A router", slug="a-router")
        an_expense()

        event = self.client.get(reverse("calendar:entry_new"))
        asset = self.client.get(reverse("assets:create"))

        offered = picker(event)
        self.assertIn(("machine:lab-1", "lab-1"), offered["Machines"])
        self.assertIn(("project:an-example", "An Example Project"), offered["Projects"])
        self.assertIn(("asset:a-router", "A router"), offered["Assets"])
        # A kind with a row per purchase is never a list to scroll.
        self.assertNotContains(event, 'value="expense:')
        taken = [value for choices in picker(asset).values() for value, _name in choices]
        self.assertIn("machine:lab-1", taken)
        self.assertNotIn("project:an-example", taken)
        # Nothing to offer is no field.
        self.assertNotIn("paid_from", self.client.get(reverse("expenses:create")).context["form"].fields)

    def test_choices_of_one_name_are_told_apart_by_the_note_their_model_says(self):
        for slug, bought in (("one", date(2026, 1, 5)), ("two", date(2026, 3, 9))):
            Asset.objects.create(item_name="A router", slug=slug, purchase_date=bought)
        Asset.objects.create(item_name="A switch", slug="switch", purchase_date=date(2026, 1, 5))
        assets = Asset.objects.in_bulk(field_name="slug")
        principal = internal_principal("test")

        picked = dict(references.choices(Entry._meta.get_field("about"), principal=principal)[1:])["Assets"]
        listed = command_targets.resource_options("assets", principal=principal, key="slug")

        for offered in (
            {value.removeprefix("asset:"): label for value, label in picked},
            {option.value: option.label for option in listed},
        ):
            self.assertEqual(offered["switch"], "A switch")
            for slug in ("one", "two"):
                self.assertIn(assets[slug].bought_note, offered[slug])

    def test_a_held_reference_whose_thing_has_gone_is_still_offered_and_said_to_be_gone(self):
        a_machine()
        gone = "No longer in HQ"
        for held, said in (
            (("machine:lab-9", "The old server"), [("machine:lab-9", "The old server")]),
            (("machine:lab-9", ""), [("machine:lab-9", "machine:lab-9")]),
            (("machine:lab-1", "lab-1"), None),
        ):
            with self.subTest(held=held):
                field = Asset._meta.get_field("infrastructure")
                choices = references.choices(field, principal=internal_principal("test"), held=held)
                self.assertEqual(dict(choices[1:]).get(gone), said)


class ReferencedByTests(TestCase):
    def test_a_thing_lists_what_names_it_under_each_references_heading(self):
        asset = Asset.objects.create(
            item_name="A server", slug="a-server", purchase_date=date(2025, 1, 5), infrastructure="machine:lab-1"
        )
        Entry.objects.create(title="Replace the fan", starts_on=date(2026, 3, 1), about="machine:lab-1")
        Entry.objects.create(
            title="Dust the rack", starts_on=date(2026, 3, 1), repeat="monthly", about="asset:a-server"
        )
        expense = an_expense(about="machine:lab-1")
        principal = internal_principal("test")

        def listed(groups):
            return {
                group.heading: [(item.link.label, item.link.url, item.note) for item in group.items] for group in groups
            }

        # An expense's date is its note, never part of its name.
        self.assertEqual(
            listed(references.referenced_by("machine", "lab-1", principal=principal)),
            {
                "Assets": [("A server", asset.get_absolute_url(), "Bought Jan\xa05,\xa02025")],
                "On the calendar": [("Replace the fan", mock.ANY, "Mar\xa01")],
                "Expenses": [(expense.label, expense.get_absolute_url(), "Mar\xa01\xa0· $12.00")],
            },
        )
        self.assertEqual(
            listed(references.referenced_by_row(asset, principal=principal)),
            {"On the calendar": [("Dust the rack", mock.ANY, "Every month")]},
        )


class PageTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, email="operator@example.com")
        a_machine()
        self.asset = Asset.objects.create(
            item_name="A server", slug="a-server", infrastructure="machine:lab-1", infrastructure_name="lab-1"
        )

    def test_a_records_page_draws_what_changed_on_it_and_what_is_open_about_it(self):
        shelf = Asset.objects.create(item_name="A shelf", slug="a-shelf", infrastructure="machine:gone")

        response = self.client.get(shelf.get_absolute_url())

        self.assertIn("Recent changes", " ".join(texts(response, "h2")))
        self.assertIn("Links to machine:gone, which doesn't exist", text(response))

    def test_two_records_one_names_link_each_other(self):
        """Every way a record of the host holds another, by whichever page is opened."""

        records = (
            self.asset,
            Project.objects.create(name="A project", slug="a-project"),
            ContentItem.objects.create(title="A writeup", slug="a-writeup"),
            DocumentationRecord.objects.create(doc_id="rb-example", title="A runbook"),
            an_expense(),
            Receipt.objects.create(vendor="Example Registrar", original_filename="a.pdf"),
            Entry.objects.create(title="Replace the fan", starts_on=date(2026, 3, 1)),
        )

        def hold(holder, field, value):
            if field.many_to_many:
                getattr(holder, field.name).set([value] if value else [])
            else:
                type(holder).objects.filter(pk=holder.pk).update(**{field.name: value})

        for holder, held in permutations(records, 2):
            named = getattr(held, "referable", None)
            for field in holder._meta.get_fields():
                if isinstance(field, ReferenceField) and named and field.accepts(named.kind):
                    value, none = str(references.reference_to(held)), ""
                elif isinstance(field, models.ManyToManyField | models.ForeignKey) and field.related_model is type(
                    held
                ):
                    value, none = held, None
                else:
                    continue
                with self.subTest(holder=holder._meta.label, field=field.name, held=held._meta.label):
                    hold(holder, field, value)
                    for page, other in permutations((holder.get_absolute_url(), held.get_absolute_url())):
                        self.assertIn(other, hrefs(self.client.get(page)))
                hold(holder, field, none)

    def test_an_asset_page_links_what_it_is(self):
        response = self.client.get(self.asset.get_absolute_url())

        said, linked = fact(response, "Tracked in HQ as")
        self.assertEqual(said, "Machine lab-1")
        self.assertEqual(
            [(link.words, link.attrs["href"], link.attrs["data-entity"]) for link in linked],
            [("lab-1", reverse("control_plane:machine", kwargs={"name": "lab-1"}), "Machine")],
        )

        # One whose machine has gone keeps its name, as text.
        Asset.objects.filter(pk=self.asset.pk).update(infrastructure="machine:lab-9", infrastructure_name="lab-9")
        self.assertEqual(
            fact(self.client.get(self.asset.get_absolute_url()), "Tracked in HQ as"), ("Machine lab-9", [])
        )
