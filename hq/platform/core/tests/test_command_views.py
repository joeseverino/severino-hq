"""The registry-driven command page: who is given its form, what it opens
holding, what it refuses, and what it answers with and where. What every
command's page says is held by the walk over them all (``test_command_pages``)."""

from contextlib import nullcontext
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.http import QueryDict
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.projects.models import Project
from hq.platform.application import references
from hq.platform.application.absence import DoesNotApply
from hq.platform.application.capabilities import Ran, capability_registry, command_spec
from hq.platform.application.certificate_renewal import RENEWALS
from hq.platform.application.command_center import command_center
from hq.platform.application.command_forms import CONFIRMATION, command_form_class
from hq.platform.application.command_routes import command_url
from hq.platform.application.command_targets import capability_target_options, record_options
from hq.platform.application.integration_specs import capability_schema
from hq.platform.application.markup_testing import elements, links, select, text, within
from hq.platform.application.references import Referable, Target
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tests.writers import drawn_key
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.core.command_views import _result_projection
from hq.platform.core.models import AuditLog, IdempotencyRecord
from hq.platform.core.testing import SignedInTestCase, declare, managing_everything
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

CREATE = "/commands/project.create/"
READER = Principal("reader", "web", frozenset({Capability.READ}))


def submits(page):
    return [element for element in within(page, "data-command-form") if element.attrs.get("type") == "submit"]


def chosen_options(page) -> list[str]:
    """The target's chosen option."""

    return [option.attrs["value"] for option in within(page, "name", "__target") if "selected" in option.attrs]


class CommandViewTests(SignedInTestCase):
    def _payload(self, *, slug="browser-command", **sent):
        key = drawn_key(self.client.get(CREATE), "data-command-form")
        return {"name": "Browser command", "slug": slug, RETRY_KEY_FIELD: key, **sent}

    # ----- who is given it

    def test_authority_is_checked_before_the_schema_is_built_and_its_refusal_recorded(self):
        with (
            mock.patch("hq.platform.application.pages.web_principal", return_value=READER),
            mock.patch("hq.platform.core.command_views.command_form_class") as form_factory,
        ):
            response = self.client.get(CREATE)

        self.assertEqual(response.status_code, 403)
        form_factory.assert_not_called()
        denied = AuditLog.objects.filter(
            action=AuditLog.Action.DENIED, metadata__capability="project.create", metadata__actor="reader"
        )
        self.assertEqual(denied.count(), 1)

    def test_a_kind_of_record_is_offered_only_to_who_may_name_it(self):
        Project.objects.create(name="An Example Account", slug="an-account")
        guarded = Target(
            "example.account",
            Project,
            Referable(key="slug", shows=("name",), role="account", requires="example.read"),
        )
        self.enterContext(mock.patch.object(references, "targets", lambda: {"example.account": guarded}))
        schema = capability_schema(command_spec("expense.create"))
        for held, offered in (({"read", "example.read"}, ["example.account:an-account"]), ({"read"}, [])):
            with self.subTest(held=held):
                options = record_options(schema, principal=Principal("a reader", "web", frozenset(held)))["paid_from"]
                self.assertEqual([option.value for option in options], offered)

    # ----- what it opens on, and leads back to

    def test_a_page_opened_for_one_thing_names_it_instead_of_listing_every_other(self):
        declare("example-certificate", "tls.certificate")
        declare("example-zone", "cloudflare.zone")

        chosen = self.client.get("/commands/tailnet.reach.allow/", {"target": "example-certificate"})
        open_ = self.client.get("/commands/tailnet.reach.allow/")

        (target,) = select(chosen, "name", "__target")
        self.assertIn("hidden", target.attrs)
        self.assertEqual(chosen_options(chosen), ["example-certificate"])
        self.assertIn(("Change", "/commands/tailnet.reach.allow/"), links(chosen))
        (target,) = select(open_, "name", "__target")
        self.assertNotIn("hidden", target.attrs)
        offered = [option.attrs["value"] for option in elements(open_, "option")]
        self.assertIn("example-certificate", offered)
        self.assertNotIn("example-zone", offered)

    def test_a_workflow_s_press_opens_only_from_the_instance_its_link_names(self):
        """A press a workflow's step takes opens holding the instance its link
        names, and is refused, saying where to start, with no link or a stale one."""

        # Inside its renewal window, so its renewal is the person's to press.
        expires = (timezone.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        declare("example-certificate", "tls.certificate", status=certificate_served(not_after=expires))

        opened = self.client.get(RENEWALS.press_url("example-certificate", "certificate.renew", "example-certificate"))
        bare = self.client.get("/commands/certificate.renew/", {"target": "example-certificate"})
        stale = self.client.get(RENEWALS.press_url("example-gone", "certificate.renew", "example-certificate"))

        self.assertEqual(chosen_options(opened), ["example-certificate"])
        self.assertNotIn("Change", [words for words, _href in links(opened)])
        self.assertNotIn("Start from Needs you", [words for words, _href in links(opened)])
        for refused in (bare, stale):
            self.assertFalse(submits(refused))
            self.assertIn("Blocked", text(refused))
            self.assertIn("Start from Needs you", [words for words, _href in links(refused)])

    def test_target_choices_cost_the_same_however_many_targets(self):
        principal = Principal("operator", "web", frozenset({Capability.READ, Capability.REQUEST_CERTIFICATE_RENEWAL}))

        def arrange(count):
            for index in range(ManagedResource.objects.count(), count):
                declare(f"example-certificate-{index}", "tls.certificate")

        assert_cost_does_not_grow(
            self,
            sizes=(1, 5),
            arrange=arrange,
            draw=lambda _count: capability_target_options(command_spec("certificate.renew"), principal=principal),
            rows=lambda options: len(options or ()),
        )

    def test_a_command_leads_back_to_its_records_or_to_the_home_it_declares(self):
        for name, label, route in (
            ("project.create", "Projects", "projects:list"),
            ("automation.source.reject", "Playbooks", "control_plane:playbooks"),
            ("lookup.name.read", "Tools", "control_plane:tools"),
        ):
            with self.subTest(command=name):
                response = self.client.get(f"/commands/{name}/")

                trail = [
                    (link.words, link.attrs["href"])
                    for link in within(response, "class", "page-trail")
                    if link.tag == "a"
                ]
                self.assertEqual(trail, [(label, reverse(route))])
                self.assertEqual([href for words, href in links(response) if words == "Cancel"], [reverse(route)])

    def test_search_starts_a_command_only_one_page_can_press_from_that_page_and_lists_a_page_once(self):
        operator = Principal("operator", "web", frozenset(Capability))
        found = {item.name: item for item in command_center("approval.approve", principal=operator)["commands"]}
        listed = [item.url for item in command_center("", principal=operator)["pages"]]

        self.assertEqual(found["approval.approve"].url, reverse("action_items"))
        self.assertTrue(found["approval.approve"].destination_label)
        self.assertEqual(len(listed), len(set(listed)))
        # A page is found by any resource it shows.
        jobs = [item.url for item in command_center("runs", principal=operator)["pages"]]
        self.assertIn(reverse("jobs:list"), jobs)

    # ----- what it refuses

    def test_unknown_and_repeated_fields_fail_before_execution(self):
        for sent, said in (
            ({"surprise": "no"}, "Unknown field: surprise"),
            ({"name": ["a", "b"]}, "Repeated field: name"),
        ):
            with self.subTest(said):
                refused = self.client.post(CREATE, self._payload(**sent))
                self.assertContains(refused, said, status_code=400)
        self.assertFalse(Project.objects.exists())
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_a_press_refused_tells_the_pages_script_its_sentence(self):
        """A press sent by a page's script, which draws no page it is answered
        with, is told why each way a command refuses it, at the refusal's status."""

        Project.objects.create(name="Taken", slug="taken")
        refusals = {
            "the command refused it": (400, CREATE, {"slug": "taken"}, None),
            "the form refused it": (400, CREATE, {"name": ""}, None),
            "the account may not": (403, CREATE, {}, READER),
            "no such command": (404, "/commands/example.missing/", {}, None),
            "the instance changed": (409, f"{CREATE}?flow=example:gone", {}, None),
        }
        for refusal, (status, address, sent, principal) in refusals.items():
            press = self._payload(**sent)
            as_principal = mock.patch("hq.platform.application.pages.web_principal", return_value=principal)
            with self.subTest(refusal), as_principal if principal else nullcontext():
                response = self.client.post(address, press, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

                self.assertEqual(response.status_code, status)
                self.assertTrue(response["Content-Type"].startswith("text/plain"))
                self.assertTrue(response.content.decode().strip())

    def test_no_command_refuses_a_press_for_its_confirmation(self):
        """A press posts the page's shared form, which is its own confirmation,
        to the command's page or a press of its own: neither form any command
        draws refuses it for the confirmation it asks or for the field itself."""

        shared = QueryDict(mutable=True)
        for field in within(self.client.get(CREATE), "id", "hq-post"):
            if field.tag == "input":
                shared.appendlist(field.attrs["name"], field.attrs.get("value", ""))
        for spec in capability_registry():
            for form_class in (command_form_class(spec), command_form_class(spec, confirms=False)):
                form = form_class(shared)
                form.is_valid()
                posted = {error.params["field"] for error in form.submission_errors if error.params}
                with self.subTest(spec.name, confirms=CONFIRMATION in form.fields):
                    self.assertNotIn(CONFIRMATION, {*form.errors, *posted})

    # ----- what it answers with, and where

    def test_a_resend_shows_the_first_result_and_says_nothing_ran_again(self):
        payload = self._payload()

        self.client.post(CREATE, payload)

        self.assertContains(self.client.post(CREATE, payload, follow=True), "Already done. Nothing ran again.")

    def test_a_workflow_s_press_sent_again_once_its_instance_is_gone_is_answered_as_the_first(self):
        expires = (timezone.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        declare("example-certificate", "tls.certificate", status=certificate_served(not_after=expires))
        url = RENEWALS.press_url("example-certificate", "certificate.renew", "example-certificate")
        managing_everything()
        sent = {
            "__target": "example-certificate",
            CONFIRMATION: "on",
            RETRY_KEY_FIELD: drawn_key(self.client.get(url), "data-command-form"),
        }

        first = self.client.post(url, sent)
        ManagedResource.objects.all().delete()
        again = self.client.post(url, sent)

        self.assertEqual(first.status_code, 302)
        self.assertEqual(again.status_code, 302)

    def test_a_result_is_shown_only_to_the_unguessable_token_its_redirect_holds(self):
        response = self.client.post(CREATE, self._payload())
        (token,) = parse_qs(urlsplit(response["Location"]).query)["result"]

        for sent, shown in (("wrong", 0), (token, 1)):
            page = self.client.get(CREATE, {"result": sent})
            self.assertEqual(len(select(page, "id", "command-result-heading")), shown)

    def test_a_change_opened_for_one_record_keeps_the_rest_of_it_and_goes_back_saying_what_it_did(self):
        """Where it was pressed (``next``), else the record's own page, never the form again."""

        project = Project.objects.create(name="Example", slug="example-back", description="An example.")
        for sent, lands in (({}, project.get_absolute_url()), ({"next": reverse("search")}, reverse("search"))):
            with self.subTest(lands=lands):
                opened = command_url("project.update", project.slug, **sent)
                page = self.client.get(opened)
                held = {name: value for name, value in page.context["form"].initial.items() if value is not None}
                response = self.client.post(
                    opened,
                    {**held, "name": f"Example {lands}", RETRY_KEY_FIELD: drawn_key(page, "data-command-form")},
                    follow=True,
                )

                self.assertRedirects(response, lands)
                self.assertEqual([each.level_tag for each in response.context["messages"]], ["success"])
                project.refresh_from_db()
                self.assertEqual((project.name, project.description), (f"Example {lands}", "An example."))

    def test_a_command_returns_to_the_page_that_offered_it_and_never_to_an_external_site(self):
        source = "/infrastructure/findings/"
        page = self.client.get(CREATE, {"next": source})
        done = self.client.post(CREATE, self._payload(next=page.context["form"].initial["next"]), follow=True)
        outside = self.client.get(CREATE, {"next": "https://attacker.example/"})

        self.assertIn(("Back", source), links(done))
        self.assertEqual(outside.context["form"].initial["next"], "")
        self.assertNotIn("attacker.example", outside.context["cancel_url"])

    def test_a_result_is_words_first_and_its_json_is_closed_only_where_they_say_it(self):
        flat = {"ok": True, "resolves": True, "answers": [{"type": "A", "value": "192.0.2.1"}]}
        nested = {"ok": True, "nested": {"deep": [1, 2]}, "mixed": [{"a": 1}, {"b": {"c": 2}}]}
        for payload, folded in ((flat, True), (nested, False)):
            key = drawn_key(self.client.get("/commands/lookup.name.read/"), "data-command-form")
            with (
                self.subTest(folded=folded),
                mock.patch("hq.platform.core.writes.run_posted", return_value=Ran(payload)),
            ):
                sent = {"name": "example.test", RETRY_KEY_FIELD: key}
                page = self.client.post("/commands/lookup.name.read/", sent, follow=True)

                self.assertEqual(page.context["sections"][0].bodies[-1].folded, folded)
                # The form holds the name just asked, so the next lookup starts from it.
                self.assertEqual(select(page, "name", "name")[0].attrs.get("value"), "example.test")


class ResultProjectionTests(SimpleTestCase):
    def test_its_table_is_the_first_list_of_flat_records_and_the_rest_that_is_flat_its_facts(self):
        """An empty list, an empty or nested record and plain values are no table."""

        missing = DoesNotApply().words
        facts, answers = _result_projection(
            {
                "ok": True,
                "count": 2,
                "note": None,
                "none": [],
                "blank": [{}],
                "nested": [{"a": [1]}],
                "first_rows": [{"b": 1, "a": 2}, {"c": 3}],
                "later_rows": [{"b": 2}],
            },
            {},
            {},
        )
        (table,) = answers.bodies

        self.assertLessEqual({("Count", "2"), ("Note", missing)}, {(fact.label, fact.value) for fact in facts})
        self.assertEqual(answers.heading, "First rows")
        self.assertEqual([column.label for column in table.columns], ["B", "A", "C"])
        self.assertEqual(
            [[cell.text for cell in row.cells] for row in table.rows], [["1", "2", missing], [missing, missing, "3"]]
        )
