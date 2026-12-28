"""That a private value is never shown in a demo, and a stand-in never stored."""

import re
from datetime import date
from decimal import Decimal

from django.apps import apps
from django.db import transaction
from django.db.models import Count, Sum
from django.test import Client, TestCase, tag
from django.urls import reverse

from hq.domains.contacts.services import REVIEW
from hq.domains.control_plane.models import CapabilityRule
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.expenses.models import Expense
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core import seeds
from hq.platform.core.audit import audited_labels
from hq.platform.core.demo_mode import demo_scope, stored_values
from hq.platform.core.example_estate.testing import throwaway_media
from hq.platform.core.models import AuditLog
from hq.platform.core.sqlite.base import StandInsShown
from hq.platform.core.sqlite.compiler import RawPrivateRead
from hq.platform.core.testing import SignedInTestCase, operator

from ..cost_sums import cost_totals, costs_by_category
from ..demo import DEMO_SESSION_KEY
from ..private_fields import private_in
from ..security import agent_subject, mcp_principal, web_principal
from .test_rendered import Crawl

PRIVATE = ("vendor", "item", "total_cost", "estimated_deductible_amount", "business_purpose", "notes")


def _expense(**given) -> Expense:
    kept = {
        "date": date(2030, 1, 2),
        "vendor": "Example Host",
        "item": "Example plan",
        "total_cost": Decimal("8123.45"),
        "business_use_percentage": 50,
        "business_purpose": "Example purpose",
        "notes": "Example note",
    }
    return Expense.objects.create(**kept | given)


def _row(expense: Expense) -> dict:
    return Expense.objects.filter(pk=expense.pk).values(*PRIVATE).get()


class StoredTests(TestCase):
    """Each way a value read in a demo reaches the database, which keeps the stored one."""

    def setUp(self):
        self.expense = _expense()
        self.before = _row(self.expense)

    def test_a_write_while_stand_ins_show_is_refused(self):
        with demo_scope(showing=True):
            for write in (
                self.expense.save,
                self.expense.delete,
                lambda: Expense.objects.update(notes=self.expense.notes),
                lambda: Expense.objects.bulk_create([Expense(vendor=str(self.expense), date=self.expense.date)]),
            ):
                with self.assertRaises(StandInsShown), transaction.atomic():
                    write()

        self.assertEqual(_row(self.expense), self.before)

    def test_a_record_read_reread_and_changed_in_a_demo_saves_what_it_holds(self):
        with demo_scope(showing=True):
            read = Expense.objects.defer("notes").get(pk=self.expense.pk)
            shown = {name: getattr(read, name) for name in PRIVATE}
            read.refresh_from_db()
            read.full_clean()
            for name in PRIVATE[:3]:
                setattr(read, name, shown[name])
            with stored_values():
                read.save()
                Expense.objects.bulk_update([read], ["vendor", "total_cost"])

        self.assertEqual(_row(self.expense), self.before)
        for name in PRIVATE:
            self.assertNotEqual(shown[name], self.before[name], name)

    def test_a_stand_in_sent_to_a_query_is_the_value_behind_it(self):
        with demo_scope(showing=True):
            given = {"vendor": self.expense.vendor, "total_cost": self.expense.total_cost}
            self.assertEqual(Expense.objects.get(**given), self.expense)
            with stored_values():
                Expense.objects.update_or_create(pk=self.expense.pk, defaults=given)
                copied = Expense.objects.create(date=self.expense.date, item="Example copy", **given)

        self.assertEqual(_row(self.expense), self.before)
        self.assertEqual(_row(copied)["vendor"], "Example Host")
        self.assertEqual(_row(copied)["total_cost"], Decimal("8123.45"))


class ShownTests(TestCase):
    def test_a_total_is_its_rows_and_a_deductible_its_share(self):
        rows = [_expense(total_cost=Decimal(cost)) for cost in ("8123.45", "12.10", "0")]
        with demo_scope(showing=True):
            total = cost_totals(Expense.objects.all())
            self.assertEqual(total.total, sum(Expense.objects.get(pk=row.pk).total_cost for row in rows))
            self.assertEqual(costs_by_category(Expense.objects.all()), (("miscellaneous", total),))
            for row in Expense.objects.all():
                self.assertAlmostEqual(row.estimated_deductible_amount, row.total_cost / 2, delta=Decimal("0.01"))
        self.assertEqual(cost_totals(Expense.objects.all()).total, Decimal("8135.55"))

    def test_a_private_column_read_raw_is_refused_and_a_count_is_not(self):
        _expense()
        with demo_scope(showing=True):
            for read in (
                lambda: list(Expense.objects.values_list("vendor")),
                lambda: Expense.objects.aggregate(Sum("total_cost")),
                lambda: Expense.objects.values("category").annotate(Sum("total_cost")).get(),
            ):
                with self.assertRaises(RawPrivateRead):
                    read()
            self.assertEqual(Expense.objects.aggregate(n=Count("vendor", distinct=True)), {"n": 1})
            self.assertTrue(Expense.objects.exists())
            self.assertEqual(Expense.objects.distinct().count(), 1)


class PressedTests(TestCase):
    """What a browser showing a demo presses acts on, and records, the real record."""

    def setUp(self):
        operator(self.client, "op")
        self.expense = _expense()
        session = self.client.session
        session[DEMO_SESSION_KEY] = True
        session.save()

    def test_an_edit_is_refused_in_words_that_say_why_and_saves_nothing(self):
        before = _row(self.expense)
        url = reverse("expenses:edit", args=(self.expense.pk,))
        sent = form_keyed({"vendor": "Sent Back", "item": "Sent Back", "date": "2030-01-02"})
        for answer in (self.client.get(url, follow=True), self.client.post(url, sent, follow=True)):
            self.assertRedirects(answer, self.expense.get_absolute_url())
            self.assertContains(answer, "Demo data is enabled")
            self.assertNotContains(answer, "Example Host")
        self.assertEqual(_row(self.expense), before)

    def test_a_new_record_and_a_removed_one_are_recorded_by_their_real_names(self):
        sent = {"date": "2030-01-05", "vendor": "Example Shop", "item": "Example part", "category": "hardware"}
        sent |= {"total_cost": "19.99", "business_use_percentage": "100"}
        self.client.post(reverse("expenses:create"), form_keyed(sent))
        made = Expense.objects.get(vendor="Example Shop")
        self.assertEqual(made.total_cost, Decimal("19.99"))

        gone = self.client.post(
            reverse("expenses:delete", args=(self.expense.pk,)), form_keyed({"confirm": "yes"}), follow=True
        )

        self.assertFalse(Expense.objects.filter(pk=self.expense.pk).exists())
        self.assertNotContains(gone, "Example Host")
        named = AuditLog.objects.filter(object_type="Expense").values_list("object_repr", flat=True)
        self.assertIn(str(made), named)
        self.assertIn("Example Host", " ".join(named))


# What each private value is planted as: a word no page has, a point on the
# map no page links, and an amount larger than any stand-in or figure of the
# estate.
MARK, PLACE = "zqplant", "73.0731,-73.0731"
PLANTED = re.compile(rf"{MARK}\w+|73\.0731|\b7,?30\d,?\d{{3}}\b|\$7\.3\d*M", re.IGNORECASE)


class _Reader(Client):
    """A client that keeps each planted value an answer holds, with the page it was on."""

    told: list[str]

    def request(self, **request):
        response = super().request(**request)
        body = b"" if response.streaming else response.content
        self.told += [f"{request['PATH_INFO']}: {found}" for found in set(PLANTED.findall(body.decode()))]
        return response


@tag("walk")
class WalkTests(Crawl, SignedInTestCase):
    """Every page of the example estate in a demo, an installed extension's
    with it: each opens, and none holds the stored value of a private field."""

    client_class = _Reader
    # The failure is the list of what each page told, said whole.
    maxDiff = None

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        with throwaway_media():
            seeds.plant("showcase", cls.user)
        for model in apps.get_models():
            _plant(model)
        _plant_records()
        _plant_asked()
        for status in ("read", "replied"):
            said = {"status": status, "admin_notes": f"{MARK}{status}", "assigned_to": f"{MARK}7"}
            said["idempotency_key"] = status
            answer = execute_capability(REVIEW, said, principal=web_principal(cls.user), target=1)
            if not answer["ok"]:
                raise AssertionError(answer)

    def test_no_page_of_a_demo_holds_a_private_value(self):
        self.client.told = []
        self.client.get("/")
        self.assertTrue(self.client.told, "the planted values show while the demo is off")
        self.client.told.clear()
        session = self.client.session
        session[DEMO_SESSION_KEY] = True
        session.save()

        refused: list[str] = []
        pages = sum(1 for _page in self.crawl(refused))
        self.client.get("/search/", {"q": MARK})

        self.assertGreater(pages, 0)
        self.assertEqual([*refused, *sorted(set(self.client.told))], [])


def _plant(model) -> None:
    """Each private value ``model`` holds changed to a planted one, through a
    save where the model is audited, so its history holds them too."""

    kinds = private_in(model)
    if not kinds:
        return
    columns = [model._meta.get_field(name) for name in kinds]
    rows = list(model._base_manager.all())
    for number, row in enumerate(rows):
        for column in columns:
            held = vars(row).get(column.attname)
            if held and column.editable | (not column.generated):
                setattr(row, column.attname, _planted(held, number, column.max_length))
        if model in audited_labels():
            row.save()
    if model not in audited_labels():
        model._base_manager.bulk_update(rows, [each.attname for each in columns if not each.generated])


def _planted(held, number: int, longest: int | None):
    if isinstance(held, str):
        if re.fullmatch(r"[\d.-]+,[\d.-]+", held):
            return PLACE
        return f"{MARK}{number}"[: longest or None]
    if isinstance(held, Decimal):
        return Decimal(7_300_000 + number).copy_sign(held)
    return held


def _plant_records() -> None:
    """The same for each stored reading whose record shape has a private field."""

    for snapshot in ProviderInventory.objects.all():
        kinds = private_in(type(snapshot.loaded[0])) if snapshot.loaded else {}
        for number, record in enumerate(snapshot.records if kinds else ()):
            record |= {name: f"{MARK}{number}" for name in kinds if record.get(name)}
        if kinds:
            snapshot.save()


def _plant_asked() -> None:
    """Changes an agent asked for, held for approval: a record made, one edited and one deleted."""

    asker = mcp_principal()
    said = {"vendor": f"{MARK}1", "item": f"{MARK}2", "total_cost": "7300003.00", "notes": f"{MARK}4"}
    expense = str(Expense.objects.values_list("pk", flat=True)[0])
    for name, target, payload in (
        ("expense.create", None, {"date": "2030-01-05", **said}),
        ("expense.update", expense, said),
        ("expense.delete", expense, {"confirm": expense}),
        ("calendar.entry.create", None, {"title": f"{MARK}5", "starts_on": "2030-01-05"}),
        (REVIEW, 1, {"status": "archived", "admin_notes": f"{MARK}6"}),
    ):
        rule = CapabilityRule.Rule.APPROVE
        CapabilityRule.objects.create(subject=agent_subject(asker), capability=name, rule=rule)
        answer = execute_capability(name, payload | {"idempotency_key": name}, principal=asker, target=target)
        if "approval" not in answer:
            raise AssertionError(answer)
