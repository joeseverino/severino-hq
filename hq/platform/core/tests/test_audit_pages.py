"""The audit pages: the log, a change, one entry, and the registry command."""

from django.urls import reverse
from django.utils.text import capfirst

from hq.domains.control_plane.models import ManagedResource
from hq.domains.projects.models import Project
from hq.platform.application.markup_testing import hrefs, select
from hq.platform.core.audit import audited_labels
from hq.platform.core.bindings import operation_context
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import SignedInTestCase


class AuditDetailPageTests(SignedInTestCase):
    """Every row leads somewhere, and what it leads to answers the question."""

    def test_an_event_links_to_the_rest_of_its_operation(self):
        # The point of operation_id: one action touching several rows is one
        # thing that happened, not four events that share a timestamp.
        with operation_context(interface="cli", actor="op", operation="test.bulk", operation_id="op-1"):
            Project.objects.create(name="One", status=Project.Status.IDEA)
            Project.objects.create(name="Two", status=Project.Status.IDEA)
        event, other = AuditLog.objects.filter(operation_id="op-1")

        page = self.client.get(reverse("core:audit_detail", args=[event.pk]))

        self.assertIn(reverse("core:audit_detail", args=[other.pk]), hrefs(page))

    def test_an_entry_alone_in_its_operation_lists_no_others(self):
        with operation_context(interface="cli", actor="op", operation="test.one", operation_id="op-alone"):
            Project.objects.create(name="Alone", status=Project.Status.IDEA)
        (event,) = AuditLog.objects.filter(operation_id="op-alone")

        page = self.client.get(reverse("core:audit_detail", args=[event.pk]))

        self.assertEqual(select(page, "id", "other-entries"), [])

    def test_a_row_whose_record_is_gone_or_unreadable_names_none(self):
        label = audited_labels()[ManagedResource]
        for object_id in ("00000000-0000-7000-8000-000000000000", "not-a-key"):
            with self.subTest(object_id=object_id):
                row = AuditLog.objects.create(action=AuditLog.Action.DELETED, object_type=label, object_id=object_id)

                page = self.client.get(reverse("core:audit_detail", args=[row.pk]))

                self.assertEqual(page.status_code, 200)
                self.assertNotIn("about", page.context)

    def test_a_row_stored_with_hq_s_own_fields_reads_as_one_stored_without(self):
        own = {"desired_fingerprint": ["a" * 64, "b" * 64], "generation": [1, 2]}
        listed = f"Desired fingerprint: {'a' * 39}… to {'b' * 39}…"
        answer = "Spec › Answer: 192.0.2.10 to 192.0.2.11"
        for changes, message, reads in (
            ({"spec": {"Answer": ["192.0.2.10", "192.0.2.11"]}, **own}, f"{answer}; {listed}", answer),
            (own, listed, ""),
            # What its save said it meant is no list of changes.
            (own, "Certificate uploaded", "Certificate uploaded"),
            # An image by its whole digest is said by its short one.
            (
                {"spec": {"Image": [f"app@sha256:{each * 64}" for each in "cd"]}},
                "",
                "Spec › Image: app@sha256:ccccccc to app@sha256:ddddddd",
            ),
        ):
            row = AuditLog.objects.create(
                action=AuditLog.Action.UPDATED,
                object_type=audited_labels()[ManagedResource],
                message=message,
                metadata={"changes": changes},
            )
            for page in (reverse("core:audit_list"), reverse("core:audit_detail", args=[row.pk])):
                with self.subTest(message=message, page=page):
                    shown = self.client.get(page).content.decode().replace("\N{NO-BREAK SPACE}", " ")
                    self.assertIn(reads, shown)
                    self.assertNotIn("a" * 20, shown)
                    self.assertNotIn("Generation", shown)

    def test_a_metadata_value_naming_a_thing_reads_as_that_thing(self):
        """A refusal's code reads as the words it declares, and a command by its
        title opening its page, never as the codes the row stores."""

        from hq.platform.application.capabilities import capability_title
        from hq.platform.application.command_routes import command_url
        from hq.platform.application.refusal_codes import Code

        command = "app_update.open"
        row = AuditLog.objects.create(
            action=AuditLog.Action.DENIED,
            object_type="Access denied",
            metadata={"reason": Code.DENIED_BY_POLICY.value, "capability": command},
        )

        extra = self.client.get(reverse("core:audit_detail", args=[row.pk])).context["sections"][1].body

        said = {str(fact.label): (str(fact.said.text), fact.said.url) for fact in extra}
        self.assertEqual(said["Reason"], (capfirst(Code.DENIED_BY_POLICY.said), ""))
        self.assertEqual(said["Capability"], (capability_title(command), command_url(command)))

    def test_an_agent_named_by_its_document_still_shows_the_client_it_was_verified_as(self):
        """The Who row reads the name the agent chose for itself, so the entry
        also says the client id HQ verified; a person's entry gains no row."""

        from unittest import mock

        document = "https://agent.example.com/oauth/client-metadata"
        for actor, shown in ((document, True), ("example-person", False)):
            with self.subTest(actor=actor):
                row = AuditLog.objects.create(
                    action=AuditLog.Action.DENIED,
                    object_type="Access denied",
                    metadata={"actor": actor, "interface": "mcp"},
                )
                with mock.patch("hq.platform.application.doors.client_names", return_value={document: "Example Agent"}):
                    extra = self.client.get(reverse("core:audit_detail", args=[row.pk])).context["sections"][1].body

                self.assertEqual(any(actor in str(fact.said.text) for fact in extra), shown)
