"""What HQ reads of a database that is not its own release's: one restored from an archive, or left by a newer release."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.platform.application import cadence
from hq.platform.application.agent_access import agents_paused
from hq.platform.application.controller import claim_next_operation
from hq.platform.application.inventory import retire_departed
from hq.platform.application.inventory_testing import asked_kinds, nothing_asked
from hq.platform.application.resource_operations import enqueue
from hq.platform.core.bindings import audit_operation
from hq.platform.core.models import LinkedAccount
from hq.platform.core.stored_json import refusals
from hq.platform.core.testing import OPERATOR, claimed, declare, managing_everything, operator

from ..models import ManagedResource, OperationRequest
from ..providers import enabled_controller_actions
from ..sealed_secret import SealedSecret

ASKED = {"requested_actor": "operator@example.com", "requested_interface": "web", "input": {"generation": 1}}


class RestoredTests(TestCase):
    def asked(self, name: str, **standing) -> None:
        """A person's apply of a record of its own, ``standing`` as the archive caught it."""

        spec = {"domain": f"{name}.example.com", "answer": "192.0.2.10"}
        record = declare(name, "adguard.rewrite", spec, observed_generation=1)
        operation, _ = enqueue(OperationRequest.Action.RECONCILE, lambda: (record, ASKED))
        OperationRequest.objects.filter(pk=operation.pk).update(**standing)

    def test_no_pass_is_given_what_the_archive_held_and_no_agent_or_session_it_held_is_let_in(self):
        managing_everything()
        lapsed = timezone.now() - timedelta(days=3)
        self.asked("queued")
        self.asked("claimed", **claimed(until=lapsed), attempt_count=1)
        nothing_asked()
        cadence.ask(every=True)
        Session.objects.create(session_key="example", session_data="", expire_date=timezone.now() + timedelta(days=1))
        # Its secrets open with one key, which the last line names for the host to hold it to.
        SealedSecret.objects.create(
            resource=ManagedResource.objects.get(key="queued"),
            slot="example",
            sealed="hq2.0a1b2c3d.AAAA",
            set_at=timezone.now(),
            set_by="example",
        )
        person = get_user_model().objects.create_user("ana")
        LinkedAccount.objects.create(user=person, provider="tailscale", login="ana@example.com")
        LinkedAccount.objects.create(
            user=person, provider="github", login="ana", account_id="1", grant="hq2.4e5f6a7b.AAAA"
        )
        said = StringIO()

        call_command("release", "--restored", stdout=said)

        self.assertRegex(said.getvalue().splitlines()[-1], r"^restored=.+\|2 pieces of work\|0a1b2c3d,4e5f6a7b$")
        self.assertIsNone(claim_next_operation("example", capabilities=enabled_controller_actions())["operation"])
        for operation in OperationRequest.objects.all():
            self.assertEqual(operation.state, OperationRequest.State.CANCELLED)
            self.assertIn("restored from a backup", str(operation.result))
        self.assertEqual((asked_kinds(), Session.objects.count(), agents_paused()), ([], 0, True))

    def test_an_archive_a_later_release_migrated_is_refused_by_the_migration_this_one_lacks(self):
        MigrationRecorder(connection).record_applied("control_plane", "9999_later")

        with self.assertRaisesMessage(CommandError, "control_plane.9999_later"):
            call_command("release", "--restored", stdout=StringIO())

    def test_a_damaged_archive_is_refused(self):
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE odd (n INTEGER CHECK (n > 0))")
            cursor.execute("PRAGMA ignore_check_constraints=1")
            cursor.execute("INSERT INTO odd VALUES (0)")
            cursor.execute("PRAGMA ignore_check_constraints=0")

        with self.assertRaisesMessage(CommandError, "damaged: CHECK constraint failed in odd"):
            call_command("release", "--restored", stdout=StringIO())

    def test_a_record_of_a_newer_releases_kind_breaks_no_page_and_leaves_with_the_next_sweep(self):
        """A rollback by hand keeps the newer release's database."""

        operator(self.client)
        declare("example-newer", "example.newer", {"domain": "newer.example.com"})

        for page in ("dashboard", "control_plane:connections", "notifications"):
            with self.subTest(page):
                self.assertEqual(self.client.get(reverse(page), secure=True).status_code, 200)
        self.assertEqual(list(refusals()), [])
        with audit_operation(operation="example.sweep", principal=OPERATOR):
            self.assertEqual(retire_departed({}), ["example-newer"])
