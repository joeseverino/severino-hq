"""A held request reads as words wherever HQ shows it, never as a payload dump."""

import json
from datetime import date
from decimal import Decimal
from typing import Any

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import ApprovalRequest, CapabilityRule
from hq.domains.control_plane.provider_spec import connection_fields
from hq.domains.control_plane.providers import PROVIDERS
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application.dependency_updates import DEPENDENCY_UPDATES
from hq.platform.core.digests import digest
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import declare, managing_everything, operator
from hq.platform.mcp.tasks import _held

from ..adoption import unmanaged
from ..approval_review import _CONTROL_FIELDS, asked, change_said, preview, title
from ..approval_subjects import DECLARATIONS
from ..approvals import APPROVE
from ..capabilities import capability_registry, command_spec, execute_capability
from ..command_targets import item_name
from ..entity_links import record_name
from ..infrastructure import AUTHORED_KINDS, ManagedResourceCommand, saved
from ..integration_specs import capability_fields
from ..inventory_testing import store
from ..markup_testing import select
from ..payload_words import field_words
from ..resource_capabilities import CREATE_CAPABILITY
from ..resource_operations import kept_live
from ..resources import list_resource
from ..security import mcp_principal, web_principal
from ..sequences import named
from .consent import pressed
from .inventory_records import A_RECORD
from .writers import keyed

# What a Python dump of a dict or a list leaves in the text.
DUMPED = ("{", "[", "'")


def dumped(words: str) -> list[str]:
    return [mark for mark in DUMPED if mark in words]


def _sample(schema: dict[str, Any]) -> Any:
    """A value of each JSON type a payload can carry, nested where it may be."""

    for option in (schema, *schema.get("anyOf", ())):
        if option.get("enum"):
            return next(filter(None, option["enum"]))
        kind = option.get("type")
        if kind == "boolean":
            return True
        if kind in ("integer", "number"):
            return 2
        if kind == "string":
            return "example"
        if kind == "array":
            item = _sample(option.get("items") or {})
            return [item, item]
    return {"name": "example", "nested": {"value": 1}}


class NewRecordTests(TestCase):
    """A request to make something says what it would make on the row it is decided from."""

    def told(self, held: ApprovalRequest) -> tuple[str, str]:
        """The request's title, and the title with its row's phrase after it. What the title names, the sentence does."""

        name = str(title(held))
        self.assertIn(name.partition(": ")[2] or name.partition(" on ")[2], str(asked(held)))
        return name, f"{name} {change_said(held)}"

    def test_a_new_record_of_every_kind_is_named_and_says_what_it_holds(self):
        for kind in AUTHORED_KINDS:
            provider = PROVIDERS[kind]
            fields = provider.schema()["properties"]
            texts = {
                name: f"example-{name}"
                for name, field in fields.items()
                if field.get("type") == "string" and not field.get("enum") and "default" not in field
            }
            spec = {**{name: _sample(field) for name, field in fields.items()}, **texts}
            command = ManagedResourceCommand(key="example-key", kind=kind, spec=spec)
            held = ApprovalRequest(
                capability=CREATE_CAPABILITY,
                payload={"key": "example-key", "kind": kind, "spec": spec},
                resource_kind=kind,
                resource_key="example-key",
                baseline=saved(command, None).baseline,
                created_at=timezone.now(),
            )
            name, row = self.told(held)
            with self.subTest(kind=kind):
                self.assertTrue(name.endswith(f": {record_name(kind, spec, 'example-key', leads=False)}"), name)
                # Its kind, once: in the title and never in the phrase after it.
                self.assertIn(provider.label.lower(), name.lower())
                self.assertNotIn(f"Type: {provider.label}", row)
                for field in set(texts) - connection_fields(provider.spec_type):
                    self.assertIn(texts[field], row)

    def test_a_held_change_s_step_opens_its_request_and_says_what_it_asks(self):
        agent, client = mcp_principal(), Client()
        person = operator(client)
        CapabilityRule.objects.create(
            subject=agent.actor, capability=CREATE_CAPABILITY, rule=CapabilityRule.Rule.APPROVE
        )
        sent = {"key": "guests", "kind": "network", "spec": {"name": "Guests", "cidr": "192.0.2.0/24"}}
        answer = execute_capability(CREATE_CAPABILITY, keyed(sent), principal=agent)
        held = ApprovalRequest.objects.get(pk=answer["approval"]["id"])
        opens = f'<strong><a href="{reverse("approvals:request", args=[held.pk])}"'

        for settle in (
            lambda: None,
            lambda: pressed(APPROVE, approval_id=str(held.pk), principal=web_principal(person)),
        ):
            settle()
            row = held.instance
            drawn = client.get(named(row.workflow).url(row)).content.decode().partition("is-sequence")[2]
            with self.subTest(state=ApprovalRequest.objects.get(pk=held.pk).state):
                self.assertIn(opens, drawn)
                self.assertIn("Range: 192.0.2.0/24", drawn)

    def test_what_every_command_would_make_is_told_but_a_sealed_value_and_a_document(self):
        for spec in capability_registry():
            if spec.target or spec.shown or spec.subject_resource in (None, DECLARATIONS):
                continue
            fields = capability_fields(spec)
            texts = {name: f"example-{name}" for name, field in fields.items() if field.get("type") == "string"}
            held = ApprovalRequest(capability=spec.name, payload=texts, created_at=timezone.now())
            name, row = self.told(held)
            sealed = {field for field in texts if fields[field].get("writeOnly")}
            if spec.subject_resource == "documentation":
                sealed = set(texts)
            with self.subTest(capability=spec.name):
                self.assertEqual({field for field in sealed if texts[field] in row}, set())
                called = item_name({field: value for field, value in texts.items() if field not in sealed})
                self.assertIn(called, name)


class HeldChangeTests(TestCase):
    """What approving writes is on the page it is approved from and on its notification row."""

    def hold(
        self, payload: dict[str, Any], baseline: dict[str, Any], capability: str = "asset.update"
    ) -> ApprovalRequest:
        return ApprovalRequest(
            capability=capability,
            target="nas",
            payload=payload,
            baseline=baseline,
            requested_actor="example-agent",
            created_at=timezone.now(),
        )

    def test_a_field_an_approval_clears_is_on_the_page_it_is_approved_from(self):
        asset = Asset.objects.create(
            item_name="NAS", slug="nas", notes="Keep the spare", total_cost=Decimal("120.00"), vendor="Example"
        )
        # Listed by name, which is not the order of the slugs a read gives.
        linked = [Project.objects.create(name=name, slug=slug) for name, slug in (("B", "a"), ("A", "b"))]
        asset.related_projects.set(linked)
        sent = {"notes": "", "business_use_percentage": 0, "vendor": "Example", "total_cost": 120}
        agent = mcp_principal()
        CapabilityRule.objects.create(subject=agent.actor, capability="asset.update", rule=CapabilityRule.Rule.APPROVE)
        answer = execute_capability(
            "asset.update",
            keyed({**sent, "related_projects": ["a", "b"]}),
            principal=agent,
            target="nas",
        )
        held = ApprovalRequest.objects.get(pk=answer["approval"]["id"])
        client = Client()
        person = operator(client)

        page = client.get(reverse("approvals:request", args=[held.pk]))
        pressed(APPROVE, approval_id=str(held.pk), principal=web_principal(person))

        asset.refresh_from_db()
        self.assertEqual((asset.notes, asset.business_use_percentage), ("", 0))
        self.assertContains(page, "Keep the spare")
        shown = {row.label: (row.before, row.after, row.change) for row in page.context["view"].review["preview"].rows}
        # A field sent as the record holds it, a cost in any form or the records it links, is no change.
        self.assertEqual(len(shown), 2, shown)
        self.assertEqual(shown["Notes"], ("Keep the spare", "", "cleared"))
        self.assertIn(("100", "0", "changed"), shown.values())

    def test_a_row_says_the_change_first_and_a_request_that_changes_nothing_says_so(self):
        unchanged = "No value changes"
        known = {"item_name": "NAS", "notes": "Keep the spare", "vendor": ""}
        for payload, said in (
            ({"item_name": "NAS 2"}, ": NAS 2, was NAS"),
            ({"notes": ""}, "Notes: cleared, was Keep the spare"),
            # How many first, so a line cut short never reads as one change.
            ({"notes": "", "item_name": "NAS 2"}, "2 changes: item name, notes"),
            # More than a line holds are their count alone.
            ({"notes": "", "item_name": "NAS 2", "vendor": "Example", "serial_number": "7"}, "4 changes"),
            ({"vendor": "Example"}, "Vendor: Example"),
            ({"notes": "Keep the spare", "vendor": ""}, unchanged),
            # What it was before is not known, so it is told however blank.
            ({"serial_number": ""}, "Serial number: cleared"),
        ):
            with self.subTest(payload=payload):
                held = self.hold(payload, known)
                self.assertTrue(str(change_said(held)).endswith(said), change_said(held))
                self.assertEqual(preview(held).empty, said == unchanged)
                # A value that ends up empty is never said to be set.
                self.assertNotIn("sent", {row.change for row in preview(held).rows if not row.after})

    def test_the_sentence_says_the_side_a_switch_sets_and_the_value_it_clears(self):
        spec = command_spec(DEPENDENCY_UPDATES)
        cleared = self.hold({"notes": ""}, {"notes": "Keep the spare", "name": "NAS"})

        self.assertTrue(str(asked(cleared)).endswith("wants to clear the “Notes” of NAS"), asked(cleared))
        for value, variant in ((True, "on"), (False, "off")):
            switched = self.hold({"dependency_updates": value}, {}, DEPENDENCY_UPDATES)
            self.assertIn(spec.words(variant).lower(), str(asked(switched)))

    def test_keeping_the_live_record_shows_what_is_declared_becoming_it(self):
        store("cloudflare.dns_record", A_RECORD)
        (live,) = unmanaged()
        declared = {**live.spec, "proxied": False}
        kept = kept_live(None, declare("photos", "cloudflare.dns_record", declared))
        held = ApprovalRequest(
            capability="infrastructure.resource.accept_observed",
            target="photos",
            resource_kind="cloudflare.dns_record",
            baseline=kept.baseline,
        )

        rows = [(row.label, row.before, row.after) for row in preview(held).rows]
        self.assertEqual(rows, [("Proxied", "no", "yes")])


class HeldEditInTheQueueTests(TestCase):
    """Notifications offers a held edit only once it has read the record again, so
    each table that read takes is one its derivation declares."""

    def test_its_row_is_never_cut_to_one_line(self):
        Asset.objects.create(item_name="NAS", slug="nas", total_cost=1)
        agent = mcp_principal()
        CapabilityRule.objects.create(subject=agent.actor, capability="asset.update", rule="approve")
        held = execute_capability("asset.update", keyed({"vendor": "Example"}), principal=agent, target="nas")
        self.assertEqual(held["status"], "awaiting_approval")
        client = Client()
        operator(client)

        page = client.get(reverse("notifications"))

        self.assertIn("Vendor: Example", [each.text for each in select(page, "data-notification-detail")])
        self.assertFalse(select(page, "data-phrase"))

    def test_a_held_edit_of_every_record_kind_is_on_the_queue(self):
        from hq.domains.contacts import inbox
        from hq.domains.content.models import ContentItem
        from hq.domains.docs_index.models import DocumentationRecord
        from hq.domains.expenses.models import Expense

        from ..dashboard import readable_notifications

        Asset.objects.create(item_name="NAS", slug="nas", total_cost=1)
        Project.objects.create(name="Example", slug="example")
        ContentItem.objects.create(title="Example", slug="example")
        DocumentationRecord.objects.create(title="Example", doc_id="example")
        expense = Expense.objects.create(date=timezone.localdate(), vendor="Example", item="Example", total_cost=1)
        managing_everything(("cloudflare_api", "example"))
        ids = {"account_id": "example", "database_id": "example", "connection_ref": "example"}
        store(inbox.READING, {**ids, "id": 7, "status": "new", "name": "Example", "message": "Hello"})
        reader, agent = web_principal(operator(Client())), mcp_principal()
        for capability, target, payload in (
            ("asset.update", "nas", {"notes": "Spare"}),
            ("project.update", "example", {"notes": "Spare"}),
            ("content.update", "example", {"notes": "Spare"}),
            ("documentation.update", "example", {"notes": "Spare"}),
            ("expense.update", expense.pk, {"notes": "Spare"}),
            ("contact.submission.review", 7, {"status": "read"}),
        ):
            with self.subTest(capability=capability):
                CapabilityRule.objects.create(subject=agent.actor, capability=capability, rule="approve")
                held = execute_capability(capability, keyed(payload), principal=agent, target=target)

                notified = readable_notifications(reader)

                self.assertIn(held["approval"]["id"], str(notified))


class HeldLinkedDocTests(TestCase):
    """What a held change says of the docs a record links is each reader's."""

    HIDDEN = "example-restricted"

    @classmethod
    def setUpTestData(cls):
        cls.hidden, cls.shared = (
            DocumentationRecord.objects.create(doc_id=name, title=f"The {name} doc", sensitivity=level)
            for name, level in ((cls.HIDDEN, "restricted"), ("example-shared", "internal"))
        )
        cls.writeup = ContentItem.objects.create(title="A writeup", slug="a-writeup")
        cls.expense = Expense.objects.create(
            date=date(2026, 1, 2), vendor="Example", item="Example disk", total_cost=Decimal("5.00")
        )
        cls.agent = mcp_principal()
        for capability in ("content.update", "expense.update"):
            CapabilityRule.objects.create(
                subject=cls.agent.actor, capability=capability, rule=CapabilityRule.Rule.APPROVE
            )

    def ask(self, capability: str, target: str, payload: dict[str, Any]) -> tuple[ApprovalRequest, str, str]:
        """The request held, its notification row's phrase, and all an agent and the audit log read of it."""

        ApprovalRequest.objects.all().delete()
        answer = execute_capability(capability, keyed(payload), principal=self.agent, target=target)
        held = ApprovalRequest.objects.get(pk=answer["approval"]["id"])
        reads = [list_resource(name, {}, principal=self.agent)["items"] for name in ("notifications", "approvals")]
        (row,) = (item for item in reads[0] if str(held.pk) in str(item))
        logged = AuditLog.objects.filter(object_id=str(held.pk)).values("message", "metadata")
        return held, row["gist"], json.dumps([answer, *reads, _held(held), *logged], default=str)

    def test_a_linked_doc_is_named_only_to_a_reader_who_may_read_it(self):
        client = Client()
        operator(client)
        said = {}
        for hidden in (False, True):
            self.writeup.related_documentation.set([self.hidden] if hidden else [])
            self.expense.related_documentation = self.hidden if hidden else None
            self.expense.save()
            for capability, target, blank in (
                ("content.update", self.writeup.slug, []),
                ("expense.update", str(self.expense.pk), None),
            ):
                with self.subTest(capability=capability, hidden=hidden):
                    held, row, told = self.ask(capability, target, {"related_documentation": blank})
                    page = client.get(reverse("approvals:request", args=[held.pk]))

                    self.assertNotIn(self.HIDDEN, told)
                    # Nor can a caller check a guess at what the baseline holds against its answer.
                    covered = {key: getattr(held, key) for key in ("capability", "target", "payload", "baseline")}
                    self.assertNotIn(digest(covered), told)
                    self.assertIn("changed", row)
                    # The same words with none linked, so they never tell that one is.
                    self.assertEqual(said.setdefault(capability, row), row)
                    self.assertEqual(self.HIDDEN in page.content.decode(), hidden)

    def test_the_docs_a_reader_may_read_are_told_beside_one_it_may_not(self):
        self.writeup.related_documentation.set([self.hidden, self.shared])

        held, row, told = self.ask("content.update", self.writeup.slug, {"related_documentation": []})

        self.assertIn(self.shared.doc_id, row)
        self.assertNotIn(self.HIDDEN, told)
        (untold,) = preview(held).rows
        self.assertEqual((untold.before, bool(untold.note)), (self.shared.doc_id, True))


class EveryCapabilityPreviewTests(TestCase):
    """A guard over the real registry: whatever a capability takes, its held
    request is described in words, created, changed or deleted."""

    def test_every_record_capability_previews_in_words(self):
        for spec in capability_registry():
            if spec.subject_resource == DECLARATIONS:
                continue  # a declaration is compared by path, as a document
            payload = {field: _sample(schema) for field, schema in capability_fields(spec).items()}
            # A deletion is shown by what the record holds now.
            baseline = payload if spec.effect == "destructive" else {}
            for target in ("", "example"):
                shown = preview(
                    ApprovalRequest(capability=spec.name, target=target, payload=payload, baseline=baseline)
                )
                said = [shown.label] + [part for row in shown.rows for part in (row.before, row.after)]
                with self.subTest(capability=spec.name, target=target):
                    self.assertEqual(dumped(" ".join(said)), [], said)

    def test_every_field_a_change_sends_is_told_blank_false_and_zero_among_them(self):
        blanks = (None, "", 0, False, [])
        for spec in capability_registry():
            if spec.shown or spec.effect == "destructive":
                continue
            # A declaration's settings are compared by path, as a document.
            steers = {*_CONTROL_FIELDS, "spec"}
            sends = {name: schema for name, schema in capability_fields(spec).items() if name not in steers}
            for baseline in ({}, {name: _sample(schema) for name, schema in sends.items()}):
                for blank in blanks:
                    shown = preview(
                        ApprovalRequest(
                            capability=spec.name,
                            target="example",
                            payload=dict.fromkeys(sends, blank),
                            baseline=baseline,
                        )
                    )
                    told = " ".join(row.label for row in shown.rows)
                    with self.subTest(capability=spec.name, blank=blank, known=bool(baseline)):
                        for name, schema in sends.items():
                            self.assertIn(field_words(name, schema), told)

    def test_a_declaration_s_edit_tells_what_it_sends_beside_its_settings_or_without_them(self):
        settings = {"domain": "photos.example.com", "answer": "192.0.2.10"}
        record = declare("photos", "adguard.rewrite", settings)
        whole = {"key": "photos", "kind": "adguard.rewrite", "spec": settings, "enabled": False}
        change = saved(ManagedResourceCommand(**whole), record)
        for sent in (whole, {"enabled": False}):
            shown = preview(
                ApprovalRequest(
                    capability="infrastructure.resource.update",
                    target="photos",
                    resource_kind="adguard.rewrite",
                    payload=sent,
                    baseline=change.baseline,
                )
            )
            with self.subTest(sent=sent):
                rows = [(row.label, row.before, row.after) for row in shown.rows]
                self.assertEqual(rows, [("Managed by HQ", "yes", "no")])
