"""`manage.py page_costs` walks the pages it is given as an operator, under production's settings, and
says when it could not."""

import io
import json
from contextlib import ExitStack, closing
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.db import connection
from django.test import AsyncClient, TestCase, modify_settings, override_settings

from hq.domains.projects.models import Project
from hq.platform.application import derivations, derived_store
from hq.platform.application.findings import rules, rules_testing
from hq.platform.application.plugin_testing import installed, sibling
from hq.platform.core import page_costs, server_errors
from hq.platform.core.example_estate.testing import as_production
from hq.platform.core.models import AuditLog, Revision
from hq.platform.core.testing import operator

MISSING = "/example-missing/"
# A table the findings read.
TABLE = Project._meta.db_table


def walked(*pages: str) -> dict:
    out = io.StringIO()
    call_command("page_costs", *pages, stdout=out)
    return json.loads(out.getvalue().strip().splitlines()[-1])


# A session whose renewal is due ends where nothing renews it, as production's does.
@modify_settings(MIDDLEWARE={"append": "hq.platform.core.oidc.HQSessionRenewal"})
class PageCostsTests(TestCase):
    def test_a_page_answers_the_operator_under_production_settings(self):
        user = operator()
        signed_in_at = user.last_login
        with as_production():
            said = walked("/", MISSING)

        self.assertNotIn("unread", said)
        self.assertTrue(said["revision"])
        drawn = said["pages"]["/"]
        self.assertEqual(drawn["status"], 200)
        self.assertGreater(drawn["queries"], 0)
        self.assertGreater(drawn["html_bytes"], 0)
        self.assertEqual(said["pages"][MISSING]["status"], 404)
        self.assertFalse(Session.objects.exists(), "the walk's session outlived it")
        # Read as the operator, who was not signed in for it.
        user.refresh_from_db()
        self.assertEqual(user.last_login, signed_in_at)
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.LOGIN).exists())

    def test_the_walk_names_each_extension_it_composed(self):
        with installed(sibling(), alone=True):
            said = walked()

        self.assertEqual(said["extensions"], [{"id": "example.alpha", "version": "0.0.0"}])

    def test_a_walk_nothing_signs_in_reads_nothing_and_says_so(self):
        said = walked()
        self.assertEqual((said["pages"], said["unread"]), ({}, "no active operator to sign in as"))
        self.assertTrue(said["no_operator"])
        self.assertEqual(page_costs.visit_listed(), 0)

        operator()
        with as_production(), mock.patch.object(page_costs, "_session", return_value=SessionStore()):
            said = walked("/")
        self.assertEqual(said["pages"], {})
        self.assertTrue(said["unread"])
        self.assertFalse(said["no_operator"])


class SettledTests(TestCase):
    """A page is measured on an ask that derives nothing; one that never settles says what kept it from it."""

    PAGE = "/infrastructure/findings/"

    def setUp(self):
        derivations.forget()
        self.addCleanup(derivations.forget)
        operator()

    def _cost(self, moving: int = 0) -> dict:
        """What the page costs while another process writes a table it reads before each of ``moving`` asks."""

        real, left = page_costs.visits, iter(range(moving))

        def ask(client, page):
            if next(left, None) is not None:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE {Revision._meta.db_table} SET value = value + 1 WHERE name = %s",
                        [TABLE],
                    )
            return real(client, page)

        with (
            as_production(),
            mock.patch.object(page_costs, "visits", ask),
            closing(page_costs.as_operator([self.PAGE])) as asked,
        ):
            return next(page_costs.cost(client, page) for page, client in asked)

    def test_a_write_that_ends_leaves_a_page_costing_what_it_did(self):
        quiet = self._cost()
        self.assertEqual((quiet["unsettled"], quiet["moved"]), ("", ""))
        self.assertEqual(self._cost(moving=2), quiet)

    def test_a_table_something_else_keeps_writing_is_named_and_is_no_fault_of_the_release(self):
        self.assertEqual(self._cost(moving=page_costs.ASKS)["moved"], TABLE)

    def test_an_answer_the_release_never_keeps_is_its_own_fault_whoever_else_writes(self):
        """A failure met while deriving, written on every ask, which moved the
        table the findings are keyed on; and an answer that cannot be stored."""

        never_seen = mock.Mock(__contains__=lambda *_: False, __len__=lambda _: 0, __setitem__=lambda *_: None)
        failing = rules_testing.raising(rules.RULES[0], RuntimeError("An example check raised."))
        for fault, broken in (
            ("it writes what it reads", (failing, mock.patch.object(server_errors, "_DERIVING", never_seen))),
            ("it cannot be stored", (mock.patch.object(derived_store, "pickled", return_value=None),)),
        ):
            derivations.forget()
            with self.subTest(fault), override_settings(SEVERINO_STRICT_PRINT=False), ExitStack() as held:
                for each in broken:
                    held.enter_context(each)
                found = self._cost()
                self.assertTrue(found["unsettled"])
                self.assertEqual(found["moved"], "")


class VisitListedTests(TestCase):
    """A starting process asks each listed page once, so a reader's first visit finds it warm."""

    def setUp(self):
        derivations.forget()
        self.addCleanup(derivations.forget)

    def test_a_readers_first_visit_is_answered_from_what_the_walk_derived(self):
        user = operator()
        with as_production():
            # A reader signed in before the process started, who arrives
            # through the server: the request carries where it was reached (an
            # ASGI scope), as the walk's does not.
            client = AsyncClient()
            async_to_sync(client.aforce_login)(user)
            with mock.patch.object(page_costs, "listed_pages", return_value=["/"]):
                self.assertEqual(page_costs.visit_listed(), 1)
            # The walk's own session is gone; the reader's stays.
            self.assertEqual(Session.objects.count(), 1)
            reader = {
                "path": "/",
                "query_string": "",
                "scheme": "https",
                "server": ("192.0.2.10", 8000),
                "headers": [(b"host", settings.SEVERINO_SITE_HOST.encode())],
            }

            with derivations.counting() as (ran, _served):
                response = async_to_sync(client.request)(**reader)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(dict(ran), {})

    def test_it_stops_when_told_to(self):
        operator()
        self.assertEqual(page_costs.visit_listed(lambda: False), 0)
        self.assertFalse(Session.objects.exists())
