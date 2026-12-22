"""The dashboard's settings, written through their capability."""

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import DashboardConfiguration
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import operator


class DashboardSettingsTests(TestCase):
    def setUp(self):
        operator(self.client, "op")
        self.url = reverse("dashboard_glance_settings")

    def save(self, **fields):
        return self.client.post(
            self.url, form_keyed({"weather_label": "Outside", "infrastructure_label": "Lab", **fields}), follow=True
        )

    def test_a_location_that_is_not_one_is_refused_on_the_page(self):
        for point in ("north", "a, b", "91, 0"):
            with self.subTest(point=point):
                self.save(weather_point=point)

                self.assertFalse(DashboardConfiguration.objects.filter(weather_label="Outside").exists())
