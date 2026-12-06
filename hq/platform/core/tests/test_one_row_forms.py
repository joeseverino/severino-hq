"""A single-row record's form page opens on its one row, or as its set-up
while none is stored, and saves through the command that names it by taking
no target, which keeps what it is not sent."""

from django.test import TestCase

from hq.domains.control_plane.models import DashboardConfiguration
from hq.platform.application.capabilities import capability_words
from hq.platform.application.glance import DASHBOARD_SETTINGS
from hq.platform.application.labels import SAVE_CHANGES
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.routes import reverse
from hq.platform.core.testing import operator


class OneRowFormPageTests(TestCase):
    def setUp(self):
        operator(self.client, "example-operator")
        self.url = reverse("dashboard_glance_settings")

    def test_it_opens_on_the_stored_row_and_saves_it(self):
        DashboardConfiguration.objects.create(pk=1, infrastructure_label="Example lab", weather_label="Outside")

        page = self.client.get(self.url)
        self.assertEqual(page.context["form"].initial["infrastructure_label"], "Example lab")
        self.assertEqual(page.context["form_verb"], SAVE_CHANGES)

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
        self.assertEqual(page.context["form_verb"], capability_words(DASHBOARD_SETTINGS))

        self.client.post(self.url, form_keyed({"infrastructure_label": "Example lab"}))
        self.assertEqual(DashboardConfiguration.objects.get().infrastructure_label, "Example lab")
