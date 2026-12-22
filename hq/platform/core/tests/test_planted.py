"""A planted failing test."""

from django.test import SimpleTestCase


class PlantedTests(SimpleTestCase):
    def test_planted_failure(self):
        self.assertEqual("example said", "example meant")
