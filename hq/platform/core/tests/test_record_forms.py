"""A record's form is its command's fields, and what it posts is saved."""

from datetime import date

from django.core.exceptions import ImproperlyConfigured
from django.forms import ModelForm
from django.test import TestCase
from django.urls import reverse
from django.views.generic import CreateView

from hq.domains.assets.models import Asset
from hq.domains.control_plane.models import DashboardConfiguration
from hq.domains.projects.models import Project
from hq.platform.application.capabilities import capability_words
from hq.platform.application.glance import DASHBOARD_SETTINGS
from hq.platform.application.labels import SAVE_CHANGES
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import operator
from hq.platform.core.writes import RecordFormMixin


class DerivedRecordFormTests(TestCase):
    def test_a_field_posted_on_the_form_is_saved(self):
        operator(self.client, "example-saver")

        self.client.post(
            reverse("assets:create"),
            form_keyed(
                {
                    "item_name": "Example asset",
                    "category": "other",
                    "total_cost": "1.00",
                    "business_use_percentage": "100",
                    "status": "active",
                    "warranty_date": "2030-01-31",
                }
            ),
        )

        self.assertEqual(Asset.objects.get(item_name="Example asset").warranty_date, date(2030, 1, 31))

    def test_a_record_view_that_names_a_form_of_its_own_is_refused_as_it_is_declared(self):
        with self.assertRaises(ImproperlyConfigured):
            type("NamesAForm", (RecordFormMixin, CreateView), {"model": Asset, "form_class": ModelForm})

    def test_a_slug_sent_with_spaces_around_it_is_saved_without_them(self):
        operator(self.client, "example-slugger")

        self.client.post(
            reverse("projects:create"),
            form_keyed({"name": "Example padded", "slug": "  example-padded  ", "category": "other", "status": "idea"}),
        )

        self.assertTrue(Project.objects.filter(slug="example-padded").exists())


class OneRowFormPageTests(TestCase):
    """A single-row record's form page opens on its one row, or as its set-up
    while none is stored, and saves through the command that names it by taking
    no target, which keeps what it is not sent."""

    def setUp(self):
        operator(self.client, "example-operator")
        self.url = reverse("dashboard_glance_settings")

    def test_it_opens_on_the_stored_row_and_saves_it(self):
        DashboardConfiguration.objects.create(pk=1, infrastructure_label="Example lab", weather_label="Outside")

        page = self.client.get(self.url)
        self.assertEqual(page.context["form"].initial["infrastructure_label"], "Example lab")
        self.assertEqual(page.context["verb"], SAVE_CHANGES)

        saved = self.client.post(
            self.url, form_keyed({"infrastructure_label": "Example rack", "weather_label": "Rain"})
        )
        self.assertRedirects(saved, reverse("dashboard"), fetch_redirect_response=False)
        self.assertEqual(
            list(DashboardConfiguration.objects.values_list("infrastructure_label", "weather_label")),
            [("Example rack", "Rain")],
        )

    def test_while_none_is_stored_it_opens_as_its_set_up(self):
        page = self.client.get(self.url)
        self.assertEqual(page.context["verb"], capability_words(DASHBOARD_SETTINGS))

        self.client.post(self.url, form_keyed({"infrastructure_label": "Example lab"}))
        self.assertEqual(DashboardConfiguration.objects.get().infrastructure_label, "Example lab")

    def test_a_location_that_is_not_one_is_refused_on_the_page(self):
        for point in ("north", "a, b", "91, 0"):
            with self.subTest(point=point):
                self.client.post(
                    self.url, form_keyed({"weather_label": "Outside", "weather_point": point}), follow=True
                )

                self.assertFalse(DashboardConfiguration.objects.filter(weather_label="Outside").exists())
