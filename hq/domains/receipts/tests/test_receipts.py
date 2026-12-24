"""Receipts: each file kept, served and written through its own capability, and
each receipt leading to what it paid for."""

import base64
import hashlib
import json
import tempfile
from decimal import Decimal
from unittest import mock

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from hq.domains.expenses.models import Expense
from hq.domains.receipts.models import Receipt
from hq.domains.receipts.services import REPLACE, UPDATE, UPLOAD
from hq.platform.application.capabilities import execute_capability
from hq.platform.application.markup_testing import elements, hrefs, links, select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import OPERATOR_CAPABILITIES, Capability, Principal, cli_principal
from hq.platform.core.models import AuditLog, IdempotencyRecord
from hq.platform.core.testing import operator

GRANTED = frozenset(Capability) | OPERATOR_CAPABILITIES
# Tokens granted everything, which a file still never arrives with.
CREDENTIALS = (
    Principal("example-agent", "mcp", GRANTED, granted=GRANTED),
    Principal("example-client", "api", GRANTED, granted=GRANTED),
)
# Bytes no row but the receipt's file may hold, and their base64.
CONTENT = b"%PDF-1.4 example-receipt-bytes"
ENCODED = base64.b64encode(CONTENT).decode("ascii")


def a_file(content_type: str = "application/pdf", content: str = ENCODED) -> dict[str, str]:
    return {"name": "scan.pdf", "content_type": content_type, "content": content}


class _PrivateMedia(TestCase):
    def setUp(self):
        operator(self.client, "op")
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        patcher = mock.patch.object(Receipt._meta.get_field("file").storage, "location", media.name)
        patcher.start()
        self.addCleanup(patcher.stop)

    def receipt(self, name: str = "scan.pdf", content_type: str = "application/pdf", body: bytes = b"%PDF-1.4 old"):
        receipt = Receipt.objects.create(vendor="Example Host", original_filename=name, content_type=content_type)
        receipt.file.save(name, ContentFile(body))
        return receipt

    def held(self, receipt: Receipt) -> bytes:
        receipt.refresh_from_db()
        with receipt.file.open("rb") as stored:
            return stored.read()


class UploadCapabilityTests(_PrivateMedia):
    def upload(self, file, principal=None, **payload):
        return execute_capability(
            UPLOAD, {"vendor": "Example Host", "file": file, **payload}, principal=principal or cli_principal()
        )

    def test_neither_the_audit_trail_nor_the_retry_record_holds_the_file(self):
        result = self.upload(a_file(), idempotency_key="example-upload-1")

        self.assertTrue(result["ok"], result)
        self.assertEqual(self.held(Receipt.objects.get()), CONTENT)
        digest = hashlib.sha256(CONTENT).hexdigest()
        told = {"name": "scan.pdf", "size_bytes": len(CONTENT), "sha256": digest}
        self.assertEqual(result["file"], told)
        uploaded = AuditLog.objects.get(action=AuditLog.Action.UPLOADED)
        self.assertEqual({name: uploaded.metadata[name] for name in told}, told)
        kept = [json.dumps([row.message, row.metadata]) for row in AuditLog.objects.all()] + [
            json.dumps([row.request_sha256, row.response]) for row in IdempotencyRecord.objects.all()
        ]
        self.assertTrue(IdempotencyRecord.objects.exists())
        for row in kept:
            self.assertNotIn(ENCODED, row)
            self.assertNotIn("example-receipt-bytes", row)

    def test_a_file_a_receipt_cannot_be_is_refused(self):
        for file in (a_file("text/html"), a_file(""), a_file(content="not base64!")):
            with self.subTest(file=file):
                self.assertEqual(self.upload(file)["error"]["code"], "invalid_input")
        self.assertFalse(Receipt.objects.exists())

    def test_a_token_is_refused_whatever_it_was_granted(self):
        for principal in CREDENTIALS:
            with self.subTest(interface=principal.interface):
                result = self.upload(a_file(), principal)

                self.assertEqual(result["error"]["code"], "forbidden")
                self.assertNotIn(ENCODED, str(result))
        self.assertFalse(Receipt.objects.exists())
        denied = AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__capability=UPLOAD)
        self.assertEqual(denied.count(), len(CREDENTIALS))


class FormTests(_PrivateMedia):
    def test_each_form_writes_through_the_capability_for_what_it_sends_and_keeps_the_rest(self):
        receipt = self.receipt()
        expense = Expense.objects.create(
            date="2030-01-02", vendor="Example Host", item="Hosting", total_cost=Decimal("12.00")
        )
        photo = SimpleUploadedFile("photo.png", b"\x89PNG new", content_type="image/png")
        details = {"vendor": "Example Host", "amount": "12.00", "notes": "Paid"}
        for route, sent, command, file in (
            ("edit", details, UPDATE, b"%PDF-1.4 old"),
            ("link", {"related_expense": expense.pk}, UPDATE, b"%PDF-1.4 old"),
            ("edit", {**details, "file": photo}, REPLACE, b"\x89PNG new"),
        ):
            with self.subTest(route=route, command=command):
                before = AuditLog.objects.latest("pk").pk

                response = self.client.post(reverse(f"receipts:{route}", args=[receipt.pk]), form_keyed(sent))

                self.assertRedirects(response, receipt.get_absolute_url(), fetch_redirect_response=False)
                self.assertEqual(self.held(receipt), file)
                self.assertEqual(receipt.notes, "Paid")
                asked = AuditLog.objects.filter(pk__gt=before, object_type="Receipt")
                self.assertEqual(
                    {(row.metadata["actor"], row.metadata["operation"]) for row in asked}, {("op", command)}
                )
                if route == "link":
                    self.assertEqual(receipt.related_expense, expense)

        scan = SimpleUploadedFile("scan.pdf", CONTENT, content_type="application/pdf")
        self.client.post(reverse("receipts:create"), form_keyed({**details, "file": scan}))

        self.assertEqual(self.held(Receipt.objects.exclude(pk=receipt.pk).get()), CONTENT)
        uploaded = AuditLog.objects.filter(action=AuditLog.Action.UPLOADED, metadata__operation=UPLOAD).get()
        self.assertEqual(uploaded.metadata["actor"], "op")

    def test_a_receipt_and_its_expense_each_start_from_what_the_other_says(self):
        receipt = Receipt.objects.create(vendor="Example Registrar", amount=Decimal("8.00"))

        page = self.client.get(reverse("receipts:match", args=[receipt.pk]))

        (line,) = select(page, "data-empty-state")
        (add,) = [link for link in elements(page, "a") if line in link.ancestors]
        starts = self.client.get(add.attrs["href"]).context["form"].initial
        self.assertEqual((starts["vendor"], starts["total_cost"]), ("Example Registrar", "8.00"))

        expense = Expense.objects.create(date="2030-01-02", vendor="Example Host", item="Hosting")
        (upload,) = [
            href
            for href in hrefs(self.client.get(expense.get_absolute_url()))
            if href.startswith(reverse("receipts:create"))
        ]
        self.assertEqual(self.client.get(upload).context["form"].initial["related_expense"], expense.pk)

        # What a demo shows of a receipt is not sent on to be saved as the expense's.
        self.client.post(reverse("demo_mode"), form_keyed())
        (line,) = select(shown := self.client.get(reverse("receipts:match", args=[receipt.pk])), "data-empty-state")
        (add,) = [link for link in elements(shown, "a") if line in link.ancestors]
        self.assertEqual(add.attrs["href"], reverse("expenses:create"))


class ReceiptPageFileTests(_PrivateMedia):
    """A receipt's page shows its file beside its facts: a picture of an
    image a browser draws, a link to anything else, and an offer of one where
    there is none."""

    def test_a_page_draws_only_a_picture_it_may_serve_and_links_only_a_file_it_holds(self):
        lost = Receipt.objects.create(file="receipts/lost.pdf", original_filename="lost.pdf")
        for receipt, pictured, stored in (
            (self.receipt("photo.png", "image/png"), True, True),
            (self.receipt(), False, True),
            (self.receipt("photo.heic", "image/heic"), False, True),
            (self.receipt("page.svg", "image/svg+xml"), False, True),
            (Receipt.objects.create(vendor="Example Host"), False, False),
            (lost, False, False),
        ):
            with self.subTest(file=receipt.original_filename):
                picture, file, edit = (
                    reverse(f"receipts:{name}", args=[receipt.pk]) for name in ("picture", "file", "edit")
                )

                page = self.client.get(receipt.get_absolute_url())

                drawn = [image.attrs["src"] for image in elements(page, "img")]
                self.assertEqual(drawn, [picture] if pictured else [])
                self.assertFalse(elements(page, "iframe") + elements(page, "object"))
                self.assertEqual(file in hrefs(page), stored)
                self.assertNotContains(page, "/_internal-media/")
                self.assertNotContains(self.client.get(edit), "/_internal-media/")
                if not pictured:
                    self.assertEqual(self.client.get(picture).status_code, 404)
        self.assertIn(("Replace the file", reverse("receipts:edit", args=[lost.pk])), links(page))

    def test_the_picture_is_served_inline_as_its_stored_type_and_only_the_download_is_audited(self):
        receipt = self.receipt("photo.png", "image/png", b"\x89PNG")
        before = AuditLog.objects.count()

        # A page prefetched draws its picture too, so a speculative request is answered.
        response = self.client.get(reverse("receipts:picture", args=[receipt.pk]), headers={"Sec-Purpose": "prefetch"})

        self.assertEqual((response.status_code, response["Content-Type"]), (200, "image/png"))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(response.streaming_content), b"\x89PNG")
        self.assertEqual(AuditLog.objects.count(), before)
        # Read to the end, as a server would, which closes the file.
        b"".join(self.client.get(reverse("receipts:file", args=[receipt.pk])).streaming_content)
        self.assertEqual(AuditLog.objects.count(), before + 1)

    def test_a_demo_serves_no_byte_of_a_file(self):
        receipt = self.receipt("photo.png", "image/png", b"\x89PNG")
        self.client.post(reverse("demo_mode"), form_keyed())
        for name in ("picture", "file"):
            served = self.client.get(reverse(f"receipts:{name}", args=[receipt.pk]))
            self.assertEqual((served.streaming, served["Content-Type"]), (False, "image/svg+xml"))

    def test_a_file_is_shown_in_place_only_as_a_type_that_runs_nothing(self):
        """A receipt must not be able to become a page on HQ's own origin, whatever its name says."""

        for name, stored, served, inline in (
            ("scan.pdf", "application/pdf", "application/pdf", True),
            ("note.html", "", "application/octet-stream", False),
            ("note.html", "text/html", "application/octet-stream", False),
        ):
            with self.subTest(name=name, stored=stored):
                response = self.client.get(reverse("receipts:file", args=[self.receipt(name, stored, b"example").pk]))

                self.assertEqual(b"".join(response.streaming_content), b"example")
                self.assertEqual(response["Content-Type"], served)
                self.assertEqual(response["Content-Disposition"].startswith("inline"), inline)
