"""The contact inbox: pages read the controller's stored reading, and a change
is queued for the controller. Nothing here reaches D1 or holds a credential."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.contacts.services import (
    DELETE,
    MESSAGE,
    REVIEW,
    ContactReviewCommand,
    execute_contact_delete,
    execute_contact_review,
    get_contact_submission,
    list_contact_submissions,
)
from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.permissions import Cloudflare
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.deletion import DeleteCommand
from hq.platform.application.infrastructure import managed
from hq.platform.application.markup_testing import elements
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.consent import consented
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import connection, operator

from .. import inbox

REF = "example-cloudflare"
ACCOUNT = "a" * 32


def _row(identifier, *, database="uuid-1", name="Jane Doe", status="unread", **extra):
    return {
        "connection_ref": REF,
        "account_id": ACCOUNT,
        "database_id": database,
        "database": "contacts" if database == "uuid-1" else "other",
        "id": identifier,
        "created_at": "2026-07-18 12:00:00",
        "updated_at": "2026-07-18 12:00:00",
        "name": name,
        "email": "jane@example.com",
        "message": "Hello from the contact form.",
        "status": status,
        "country": "US",
        "turnstile": "verified",
        **extra,
    }


def _read(*records, reachable=True, error=""):
    ProviderInventory.objects.update_or_create(
        kind=inbox.READING,
        defaults={"records": list(records), "observed_at": timezone.now(), "reachable": reachable, "error": error},
    )


def _principal(*capabilities):
    return Principal(actor="op", interface="web", capabilities=frozenset(capabilities))


OPERATOR = _principal(Capability.MANAGE_CONTACTS)


class InboxReadingTests(TestCase):
    def test_rows_counts_and_search_come_from_the_stored_reading(self):
        _read(
            _row(3, name="Example Person"),
            _row(2, name="Other Sender", status="read", message="about example"),
            _row(1, name="example two", status="spam"),
        )

        self.assertEqual(inbox.unread(), (1, "ok"))
        self.assertEqual([row["id"] for row in inbox.recent()], [3, 2, 1])
        self.assertEqual([row["id"] for row in inbox.search("EXAMPLE", limit=8)], [3, 1])
        self.assertEqual(
            [row["id"] for row in list_contact_submissions(query="example")["items"]],
            [3, 2, 1],
        )
        self.assertEqual([row["id"] for row in list_contact_submissions(status="read")["items"]], [2])

    def test_a_message_reads_the_same_whether_its_empty_fields_were_sent(self):
        # A deletion held for approval is measured against the whole message.
        _read(_row(1))
        before = get_contact_submission(1)
        _read(_row(1, assigned_to="", admin_notes="", browser=""))
        self.assertEqual(get_contact_submission(1), before)

    def test_a_failed_read_keeps_the_rows_and_says_so(self):
        _read(_row(1), reachable=False, error="cloudflare refused the request")

        self.assertEqual(inbox.unread(), (1, "unavailable"))
        operator(self.client, "op")
        response = self.client.get(reverse("contacts:list"))
        self.assertContains(response, "cloudflare refused the request")
        self.assertContains(response, "Jane Doe")

        ProviderInventory.objects.all().delete()
        self.assertEqual(inbox.unread(), (0, "unknown"))

    def test_the_database_is_the_only_one_or_the_one_its_setting_names(self):
        _read(_row(1), _row(2, database="uuid-2"))

        current = inbox.current()
        self.assertEqual(current.state, inbox.UNAVAILABLE)
        self.assertIn("CLOUDFLARE_D1_DATABASE_NAME", current.problem)

        with override_settings(CLOUDFLARE_D1_DATABASE_NAME="other"):
            current = inbox.current()
        self.assertEqual([row["id"] for row in current.rows], [2])
        self.assertEqual(current.database.database_id, "uuid-2")


class ContactViewTests(TestCase):
    def setUp(self):
        operator(self.client, "joe")
        _read(_row(1))
        connection("cloudflare_api", REF, manages=True)

    def test_detail_reply_link_cannot_add_headers(self):
        _read(_row(1, email="a@example.com\r\nBcc: b@example.com?cc=c@example.com"))
        body = self.client.get(reverse("contacts:detail", args=[1])).content.decode()
        self.assertIn(
            'href="mailto:a@example.comBcc%3A%20b@example.com%3Fcc%3Dc@example.com?subject=Re%3A%20your%20message"',
            body,
        )
        self.assertNotIn('href="mailto:a@example.com\r', body)

    def test_each_form_asks_for_its_change_as_who_pressed_it_and_goes_back_where_it_was_pressed(self):
        listed, detail = reverse("contacts:list"), reverse("contacts:detail", args=[1])
        unread = f"{listed}?status=unread"
        for url, sent, command, back in (
            ("contacts:set_status", {"status": "read", "next": unread}, REVIEW, unread),
            # An address of another site is never gone to.
            ("contacts:set_status", {"status": "spam", "next": "https://evil.example/"}, REVIEW, listed),
            ("contacts:detail", {"status": "replied", "assigned_to": "ada", "admin_notes": "done"}, REVIEW, detail),
            ("contacts:delete", {}, DELETE, listed),
        ):
            with self.subTest(url=url, sent=sent):
                asked = AuditLog.objects.filter(
                    metadata__operation=command, metadata__interface="web", metadata__actor="joe"
                )
                before = asked.count()

                response = self.client.post(reverse(url, args=[1]), form_keyed(sent))

                self.assertRedirects(response, back, fetch_redirect_response=False)
                self.assertGreater(asked.count(), before)
                spec = ManagedResource.objects.get(kind=inbox.DECLARATION).spec
                if command == DELETE:
                    self.assertEqual(spec["deletions"], [1])
                else:
                    (review,) = spec["reviews"]
                    self.assertEqual(review["status"], sent["status"])
                    self.assertEqual(review["assigned_to"], sent.get("assigned_to", ""))


class ReadOnlyConnectionTests(TestCase):
    """A page never offers a change the messages' connection cannot make: where
    each review and delete control would be, it says what the change needs and
    links the step that sets it up."""

    def setUp(self):
        operator(self.client, "joe")
        _read(_row(1))
        self.setup = f"{reverse('control_plane:connections')}?open=setup-cloudflare-api#setup-cloudflare-api"

    def pages(self):
        for name in ("list", "detail", "delete"):
            url = reverse(f"contacts:{name}", args=[] if name == "list" else [1])
            yield url, self.client.get(url).content.decode()

    def test_a_page_offers_a_change_only_through_a_connection_that_can_make_it(self):
        changes = [reverse(f"contacts:{name}", args=[1]) for name in ("set_status", "delete")]
        for manages, missing in ((None, "a Cloudflare API connection"), (False, "manages: 1")):
            if manages is not None:
                connection("cloudflare_api", REF, manages=manages)
            for url, page in self.pages():
                with self.subTest(url=url, missing=missing):
                    for change in changes:
                        self.assertNotIn(f'formaction="{change}"', page)
                        self.assertNotIn(f'href="{change}"', page)
                    offered = [button.words for button in elements(page, "button") if "disabled" not in button.attrs]
                    self.assertNotIn("Save note", offered)
                    self.assertIn(f'href="{self.setup}"', page)
                    self.assertIn(missing, page)
                    if manages is False:
                        self.assertIn(Cloudflare.D1_EDIT, page)

        connection("cloudflare_api", REF, manages=True)
        for url, page in self.pages():
            with self.subTest(url=url, manages=True):
                self.assertNotIn(f'href="{self.setup}"', page)
                self.assertTrue([change for change in changes if f'formaction="{change}"' in page])


class QueuedChangeTests(TestCase):
    def setUp(self):
        _read(_row(2), _row(1, status="read"))
        connection("cloudflare_api", REF, manages=True)

    def review(self, identifier, status, **fields):
        return execute_contact_review(
            ContactReviewCommand(status=status, **fields),
            consented=consented(OPERATOR),
            current=MESSAGE.record(identifier),
        )

    def test_a_review_shows_waiting_until_the_reading_holds_it_and_then_leaves_the_declaration(self):
        self.assertTrue(self.review(2, "replied", admin_notes="answered")["queued"])

        resource = ManagedResource.objects.get(kind=inbox.DECLARATION)
        self.assertEqual(
            resource.spec["reviews"], [{"id": 2, "status": "replied", "assigned_to": "", "admin_notes": "answered"}]
        )
        self.assertEqual((resource.spec["connection_ref"], resource.spec["database_id"]), (REF, "uuid-1"))
        operation = OperationRequest.objects.get(resource=resource)
        self.assertEqual((operation.action, operation.state), ("reconcile", "queued"))
        current = inbox.current()
        self.assertEqual((current.rows[0]["status"], current.rows[0]["pending"], current.waiting), ("replied", True, 1))

        _read(_row(2, status="replied", admin_notes="answered"), _row(1, status="read"))
        self.assertFalse(inbox.current().rows[0]["pending"])
        self.review(1, "spam")
        resource.refresh_from_db()
        self.assertEqual([review["id"] for review in resource.spec["reviews"]], [1])

        # What the controller refused is said where the change waits.
        ManagedResource.objects.filter(kind=inbox.DECLARATION).update(
            generation=2,
            observed_generation=1,
            conditions=[{"type": "Degraded", "status": True, "message": "cloudflare refused the request"}],
        )
        self.assertEqual(inbox.current().refused, "cloudflare refused the request")

    def test_a_review_the_consent_refuses_writes_nothing_before_it_is_refused(self):
        from dataclasses import replace

        from django.db.models.signals import post_save

        from hq.domains.control_plane.providers import PROVIDERS
        from hq.platform.application.record_errors import PolicyError
        from hq.platform.application.security import mcp_principal
        from hq.platform.application.tests.consent import another_command_writing

        saved = []
        refused = []

        def write(given):
            try:
                execute_contact_review(
                    ContactReviewCommand(status="replied"), consented=given, current=MESSAGE.record(2)
                )
            except PolicyError:
                refused.append(True)

        def noted(sender, instance, **kwargs):
            saved.append(instance.kind)

        post_save.connect(noted, sender=ManagedResource, weak=False)
        self.addCleanup(post_save.disconnect, noted, sender=ManagedResource)
        # Were the inbox a kind that waits for a person, an agent's review is
        # refused before its declaration is written, not rolled back after.
        gated = replace(PROVIDERS[inbox.DECLARATION], requires_approval=True)
        with patch.dict(PROVIDERS, {inbox.DECLARATION: gated}), another_command_writing(write) as name:
            answer = execute_capability(name, {"idempotency_key": "review-once"}, principal=mcp_principal())

        self.assertTrue(answer["ok"], answer)
        self.assertEqual(refused, [True])
        self.assertNotIn(inbox.DECLARATION, saved)

    def test_a_deletion_hides_the_row_until_it_is_gone(self):
        execute_contact_delete(DeleteCommand(confirm="2"), consented=consented(OPERATOR), current=2)

        self.assertEqual([row["id"] for row in inbox.current().rows], [1])
        self.assertEqual(ManagedResource.objects.get(kind=inbox.DECLARATION).spec["deletions"], [2])
        again = execute_contact_delete(DeleteCommand(confirm="2"), consented=consented(OPERATOR), current=2)
        self.assertTrue(again["deleted"]["already_absent"])


class NoCredentialTests(TestCase):
    """The web process reads no provider credential for the inbox."""

    def test_no_connection_family_is_declared_for_contacts(self):
        from hq.platform.application.domains import host_domains

        contacts = next(domain for domain in host_domains() if domain.id == "hq.contacts")
        self.assertIsNone(contacts.integration.connections)


NOTE = "example private note"
ASSIGNEE = "example-assignee"


class WithheldSpecTests(TestCase):
    """A queued review's note and assignee are shown only under the contacts
    capability: every generic surface for records leaves the spec out."""

    def setUp(self):
        _read(_row(2), _row(1, status="read"))
        connection("cloudflare_api", REF, manages=True)
        execute_contact_review(
            ContactReviewCommand(status="replied", assigned_to=ASSIGNEE, admin_notes=NOTE),
            consented=consented(OPERATOR),
            current=MESSAGE.record(2),
        )
        execute_contact_review(
            # The same message again: the spec changes where an audit diff would
            # show it, so the redaction is what keeps the note out.
            ContactReviewCommand(status="spam", assigned_to=ASSIGNEE, admin_notes=NOTE + " again"),
            consented=consented(OPERATOR),
            current=MESSAGE.record(2),
        )

    def test_no_generic_surface_shows_the_spec(self):
        from hq.platform.api.testing import ContractClient
        from hq.platform.api.tests.tokens import ISSUER, RESOURCE, _serving, _token
        from hq.platform.application.derived_reads import get_reading
        from hq.platform.application.security import mcp_principal
        from hq.platform.mcp import services
        from hq.platform.search_index.models import SearchDocument

        key = inbox.DECLARATION_KEY
        shown = {}
        client = ContractClient()
        with override_settings(OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE), _serving():
            asked = {"HTTP_AUTHORIZATION": f"Bearer {_token(scope='read')}"}
            for path in ("infrastructure/", f"infrastructure/{key}/"):
                answer = client.get(f"/api/v2/resources/{path}", **asked)
                self.assertEqual(answer.status_code, 200)
                shown[f"API {path}"] = answer.content.decode()
            self.assertNotEqual(client.get("/api/v2/resources/contact.submissions/", **asked).status_code, 200)

        with patch.object(services, "current_principal", mcp_principal):
            shown["MCP list"] = str(services.list_resource("infrastructure"))
            shown["MCP record"] = str(services.get_resource("infrastructure", key))

        operator(self.client, "op")
        for name in ("detail", "list", "report_download"):
            answer = self.client.get(
                reverse(f"control_plane:{name}", args=[] if name == "list" else [key]), follow=True
            )
            self.assertEqual(answer.status_code, 200)
            shown[f"page {name}"] = answer.content.decode()
        self.assertEqual(self.client.get(reverse("control_plane:edit", args=[key])).status_code, 404)

        found = SearchDocument.objects.filter(object_id=key)
        self.assertTrue(found.exists())
        shown["search"] = str(list(SearchDocument.objects.values_list("title", "identifiers", "body")))
        logged = list(AuditLog.objects.values_list("message", "metadata"))
        self.assertTrue(any("spec" in str(metadata) for _message, metadata in logged), logged)
        shown["audit log"] = str(logged)
        # Nor does the reading's own generic page list a message.
        self.assertEqual(get_reading(inbox.READING)["items"], [])

        for surface, said in shown.items():
            with self.subTest(surface=surface):
                self.assertNotIn(NOTE, said)
                self.assertNotIn(ASSIGNEE, said)

    def test_the_generic_writer_refuses_the_kind(self):
        from hq.platform.application.infrastructure import ManagedResourceCommand, save_managed_resource
        from hq.platform.application.record_errors import PolicyError

        with self.assertRaises(PolicyError):
            save_managed_resource(
                ManagedResourceCommand(key=inbox.DECLARATION_KEY, kind=inbox.DECLARATION, spec={}),
                consented=consented(_principal(Capability.MANAGE_INFRASTRUCTURE)),
                current=managed().record(inbox.DECLARATION_KEY),
            )

    def test_the_contacts_capability_sees_the_pending_review(self):
        from hq.platform.application.resources import get_resource
        from hq.platform.application.security import AuthorizationError

        found = get_resource("contact.submissions", 2, principal=OPERATOR)

        self.assertEqual(
            (found["admin_notes"], found["assigned_to"], found["pending"]), (NOTE + " again", ASSIGNEE, True)
        )
        with self.assertRaises(AuthorizationError):
            get_resource("contact.submissions", 2, principal=_principal(Capability.READ))
