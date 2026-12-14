"""A starting process visits each listed page as the operator, signing nobody in."""

from unittest import mock

from django.contrib.sessions.models import Session
from django.test import TestCase

from hq.platform.application import derivations
from hq.platform.core import first_visits
from hq.platform.core.example_estate.testing import as_production
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator


class FirstVisitsTests(TestCase):
    def setUp(self):
        derivations.forget()
        self.addCleanup(derivations.forget)

    def test_a_page_is_visited_as_the_operator_without_signing_them_in(self):
        user = operator()
        signed_in_at = user.last_login
        with as_production(), mock.patch.object(first_visits, "listed_pages", return_value=["/"]):
            self.assertEqual(first_visits.walk(), 1)

        # What the page asked is remembered, so the pass keeps it current.
        self.assertTrue(derivations._remembered())
        user.refresh_from_db()
        self.assertEqual(user.last_login, signed_in_at)
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.LOGIN).exists())
        self.assertFalse(Session.objects.exists(), "the walk's session outlived it")

    def test_with_no_operator_nothing_is_visited(self):
        self.assertEqual(first_visits.walk(), 0)

    def test_it_stops_when_told_to(self):
        operator()
        self.assertEqual(first_visits.walk(lambda: False), 0)
        self.assertFalse(Session.objects.exists())
