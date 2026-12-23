"""The theme switch: system, light or dark, drawn server-side on `<html>`."""

from django.test import TestCase

from hq.platform.application.tests.writers import keyed
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator

from ..appearance import SET_THEME, theme_for
from ..capabilities import execute_capability
from ..security import web_principal


class ThemeServiceTests(TestCase):
    def setUp(self):
        self.user = operator(username="op")
        self.person = web_principal(self.user)

    def choose(self, theme):
        return execute_capability(SET_THEME, keyed({"theme": theme}), principal=self.person)

    def test_a_choice_is_kept_and_recorded_once(self):
        self.choose("dark")
        self.choose("dark")

        self.assertEqual(theme_for(self.user), "dark")
        (event,) = AuditLog.objects.filter(object_type="Appearance")
        self.assertEqual(event.metadata["operation"], SET_THEME)
