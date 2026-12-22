"""Browser execution tests for the registry-driven command page."""

import json
from contextlib import nullcontext
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.http import QueryDict
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource
from hq.domains.projects.models import Project
from hq.platform.application.absence import DoesNotApply
from hq.platform.application.capabilities import Ran, capability_registry, command_spec
from hq.platform.application.command_forms import CONFIRMATION, command_form_class
from hq.platform.application.command_routes import command_url
from hq.platform.application.command_targets import capability_target_options, record_options
from hq.platform.application.integration_specs import capability_schema
from hq.platform.application.markup_testing import elements, links, select, text, texts, with_class, within
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.security import Capability, Principal, cli_principal
from hq.platform.application.tests.writers import drawn_key
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.core.models import AuditLog, IdempotencyRecord
from hq.platform.core.testing import SignedInTestCase, declare
from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow


def fields(page) -> set[str]:
    return {element.attrs["name"] for element in select(page, "name") if element.tag in {"input", "select", "textarea"}}


def submits(page):
    return [element for element in within(page, "data-command-form") if element.attrs.get("type") == "submit"]


def options(page) -> list[str]:
    return [option.attrs["value"] for option in elements(page, "option")]


def chosen_options(page) -> list[str]:
    """The target's chosen option."""

    return [option.attrs["value"] for option in within(page, "name", "__target") if "selected" in option.attrs]


def cells(section) -> tuple[tuple[str, ...], ...]:
    """A result list's rows, each as the words of its cells."""

    return tuple(tuple(cell.text for cell in record) for record in section.records)


def result_title(page) -> str | None:
    found = select(page, "id", "command-result-heading")
    return found[0].words if found else None


class CommandViewTests(SignedInTestCase):
    def _create_payload(self, *, slug="browser-command"):
        response = self.client.get("/commands/project.create/")
        return {
            "name": "Browser command",
            "slug": slug,
            RETRY_KEY_FIELD: drawn_key(response, "data-command-form"),
        }

    def test_unknown_command_is_404(self):
        response = self.client.get("/commands/example.missing/")

        self.assertEqual(response.status_code, 404)

    def test_authority_is_checked_before_the_schema_is_built_and_its_refusal_recorded(self):
        principal = Principal("reader", "web", frozenset({Capability.READ}))
        with (
            mock.patch("hq.platform.core.command_views.web_principal", return_value=principal),
            mock.patch("hq.platform.core.command_views.command_form_class") as form_factory,
        ):
            response = self.client.get("/commands/project.create/")

        self.assertEqual(response.status_code, 403)
        form_factory.assert_not_called()
        denied = AuditLog.objects.filter(
            action=AuditLog.Action.DENIED, metadata__capability="project.create", metadata__actor="reader"
        )
        self.assertEqual(denied.count(), 1)

    def test_form_and_machine_contract_come_from_the_registered_schema(self):
        response = self.client.get("/commands/project.create/")

        self.assertEqual(response.status_code, 200)
        self.assertLessEqual({"name", "slug", RETRY_KEY_FIELD}, fields(response))
        self.assertNotIn("__target", fields(response))

    def test_the_page_is_a_title_what_it_changes_and_one_button(self):
        response = self.client.get("/commands/project.create/")

        self.assertEqual([button.words for button in submits(response)], [command_spec("project.create").title])
        self.assertNotIn("project.create", text(response))
        for built in ("manage_projects", "JSON Schema", "Strict input", "Run command", "additionalProperties"):
            self.assertNotContains(response, built)
        for built in ("Handler", "Preview"):
            self.assertNotIn(built, text(response))

    def test_a_command_page_says_what_the_command_does_as_search_does(self):
        for name in ("infrastructure.resource.update", "lookup.name.read"):
            with self.subTest(command=name):
                (lede,) = with_class(self.client.get(f"/commands/{name}/"), "page-lede")
                self.assertEqual(lede.words, command_spec(name).summary)

    def test_the_commands_address_opens_the_list_of_every_command(self):
        response = self.client.get("/commands/")

        self.assertRedirects(response, f"{reverse('search')}#commands")
        listed = within(self.client.get(reverse("search")), "id", "commands")
        self.assertIn(command_url("lookup.name.read"), [element.attrs.get("href") for element in listed])

    def test_the_trail_names_where_the_form_lives(self):
        response = self.client.get("/commands/project.create/")

        trail = [
            (link.words, link.attrs["href"]) for link in within(response, "class", "page-trail") if link.tag == "a"
        ]
        self.assertEqual(trail, [("Projects", "/projects/")])

    def test_a_command_with_a_home_leads_back_there(self):
        """A command whose records are no resource of its own leads back, by
        its navigation's name, from its trail and its Cancel, to the page it
        declares (Reject a scanned commit, of Playbooks), else to its domain's
        page (a lookup, of Tools)."""

        for name, label, route in (
            ("automation.source.reject", "Playbooks", "control_plane:playbooks"),
            ("lookup.name.read", "Tools", "control_plane:tools"),
        ):
            with self.subTest(command=name):
                home = reverse(route)
                response = self.client.get(f"/commands/{name}/")

                trail = [
                    (link.words, link.attrs["href"])
                    for link in within(response, "class", "page-trail")
                    if link.tag == "a"
                ]
                self.assertEqual(trail, [(label, home)])
                cancels = [href for words, href in links(response) if words == "Cancel"]
                self.assertEqual(cancels, [home])

    def test_a_field_reads_as_its_model_declares_it(self):
        response = self.client.get("/commands/project.create/")

        (status,) = select(response, "name", "status")
        self.assertEqual(status.tag, "select")
        self.assertIn(Project.Status.ACTIVE.label, [option.words for option in within(response, "name", "status")])
        (notes,) = select(response, "name", "notes")
        self.assertEqual(notes.tag, "textarea")

    def test_a_page_opened_for_one_thing_names_it_instead_of_listing_every_other(self):
        declare("example-certificate", "tls.certificate")
        declare("example-other", "tls.certificate")

        chosen = self.client.get("/commands/tailnet.reach.allow/", {"target": "example-certificate"})
        open_ = self.client.get("/commands/tailnet.reach.allow/")

        (target,) = select(chosen, "name", "__target")
        self.assertIn("hidden", target.attrs)
        self.assertEqual(chosen_options(chosen), ["example-certificate"])
        self.assertIn("example-certificate", text(chosen))
        self.assertIn(("Change", "/commands/tailnet.reach.allow/"), links(chosen))
        (target,) = select(open_, "name", "__target")
        self.assertNotIn("hidden", target.attrs)
        self.assertIn("Choose one…", text(open_))

    def test_a_workflow_s_press_opens_only_from_the_instance_its_link_names(self):
        """A press a workflow's step takes opens holding the instance its link
        names, and is refused, saying where to start, with no link or a stale one."""

        from datetime import timedelta

        from django.utils import timezone

        from hq.platform.application.certificate_renewal import RENEWALS

        # Inside its renewal window, so its renewal is the person's to press.
        expires = (timezone.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        declare("example-certificate", "tls.certificate", status=certificate_served(not_after=expires))
        renew = RENEWALS.press_url("example-certificate", "certificate.renew", "example-certificate")

        opened = self.client.get(renew)
        bare = self.client.get("/commands/certificate.renew/", {"target": "example-certificate"})
        stale = self.client.get(RENEWALS.press_url("example-gone", "certificate.renew", "example-certificate"))

        self.assertEqual(chosen_options(opened), ["example-certificate"])
        self.assertNotIn("Change", [words for words, _href in links(opened)])
        for refused in (bare, stale):
            self.assertEqual(refused.status_code, 409)
            self.assertFalse(select(refused, "name", "__target"))
        self.assertIn("Needs you", text(bare))

    def test_targeted_command_derives_its_target_control(self):
        Project.objects.create(name="HQ", slug="hq")
        response = self.client.get("/commands/project.update/", {"target": "hq"})

        self.assertEqual(response.status_code, 200)
        self.assertLessEqual({"__target", "__expected_updated_at"}, fields(response))
        self.assertEqual(chosen_options(response), ["hq"])

    def test_retry_keys_are_automatic_and_target_language_is_operator_facing(self):
        declare("example-certificate", "tls.certificate")
        declare("example-zone", "cloudflare.zone")
        response = self.client.get("/commands/tailnet.reach.allow/")

        (label,) = select(response, "for", "id___target")
        self.assertEqual(label.words.removesuffix(" *"), "TLS certificate")
        # A list of the records says what to choose, so the target draws no help.
        self.assertNotIn("The certificate used by a machine HQ could not reach.", text(response))
        self.assertIn("example-certificate", options(response))
        self.assertNotIn("example-zone", options(response))
        (key,) = [
            field for field in within(response, "data-command-form") if field.attrs.get("name") == RETRY_KEY_FIELD
        ]
        self.assertEqual(key.attrs["type"], "hidden")
        self.assertNotIn("Idempotency Key", text(response))
        self.assertNotContains(response, "allow_reach")
        self.assertNotContains(response, "provider work runs outside this page request")

    def test_a_choice_says_its_name_and_a_type_stands_under_no_heading(self):
        schema = capability_schema(command_spec("infrastructure.controller.refresh"))
        offered = record_options(schema, principal=cli_principal())

        kinds = offered["kinds"] or ()
        self.assertTrue(kinds)
        for option in kinds:
            self.assertNotIn(option.value, option.label)
            self.assertEqual(option.group, "")

    def test_target_choices_cost_the_same_however_many_targets(self):
        principal = Principal(
            "operator",
            "web",
            frozenset({Capability.READ, Capability.REQUEST_CERTIFICATE_RENEWAL}),
        )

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

    def test_update_hydrates_the_selected_resource_and_concurrency_guard(self):
        resource = declare(
            "example-record",
            "cloudflare.dns_record",
            {"name": "www.example.test", "type": "A", "content": "192.0.2.1"},
            enabled=True,
        )

        response = self.client.get(
            "/commands/infrastructure.resource.update/",
            {"target": resource.key},
        )
        form = response.context["form"]

        self.assertEqual(form["__target"].value(), resource.key)
        self.assertEqual(form["key"].value(), resource.key)
        self.assertEqual(form["kind"].value(), resource.kind)
        self.assertEqual(json.loads(form["spec"].value()), resource.spec)
        self.assertTrue(form["enabled"].value())
        self.assertEqual(form["__expected_updated_at"].value(), resource.updated_at.isoformat())
        self.assertContains(response, "data-command-hydrate-target")

    def test_success_uses_prg_and_the_application_audit_boundary(self):
        response = self.client.post("/commands/project.create/", self._create_payload(), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(result_title(response), "Result")
        self.assertTrue(Project.objects.filter(slug="browser-command").exists())
        audit = AuditLog.objects.get(object_type="Project")
        self.assertEqual(audit.metadata["interface"], "web")
        self.assertEqual(audit.metadata["operation"], "project.create")

    def test_a_contextual_command_returns_to_the_workflow_that_offered_it(self):
        source = "/infrastructure/findings/"
        page = self.client.get("/commands/project.create/", {"next": source})
        payload = {
            "name": "Contextual command",
            "slug": "contextual-command",
            RETRY_KEY_FIELD: drawn_key(page, "data-command-form"),
            "next": page.context["form"].initial["next"],
        }

        response = self.client.post("/commands/project.create/", payload, follow=True)

        self.assertIn(("Back", source), links(response))

    def test_a_command_never_returns_to_an_external_site(self):
        response = self.client.get("/commands/project.create/", {"next": "https://attacker.example/"})

        self.assertEqual(response.context["form"].initial["next"], "")
        self.assertEqual(response.context["return_url"], "")

    def test_the_drawn_key_replays_an_exact_retry_and_refuses_changed_input_at_its_status(self):
        payload = self._create_payload(slug="safe-retry")

        first = self.client.post("/commands/project.create/", payload)
        second = self.client.post("/commands/project.create/", payload, follow=True)
        changed = self.client.post("/commands/project.create/", {**payload, "slug": "changed-request"})

        self.assertEqual(first.status_code, 302)
        self.assertContains(second, "Already done. Nothing ran again.")
        self.assertEqual(Project.objects.filter(slug="safe-retry").count(), 1)
        self.assertEqual(IdempotencyRecord.objects.count(), 1)
        self.assertContains(changed, "already used for a different request", status_code=409)

    def test_unknown_and_repeated_fields_fail_before_execution(self):
        payload = self._create_payload(slug="strict-browser")
        unknown = self.client.post("/commands/project.create/", {**payload, "surprise": "no"})
        repeated = self.client.post(
            "/commands/project.create/",
            {**payload, "name": ["One", "Two"], RETRY_KEY_FIELD: "web:repeat"},
        )

        self.assertEqual(unknown.status_code, 400)
        self.assertContains(unknown, "Unknown field: surprise", status_code=400)
        self.assertEqual(repeated.status_code, 400)
        self.assertContains(repeated, "Repeated field: name", status_code=400)
        self.assertFalse(Project.objects.filter(slug="strict-browser").exists())
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

    def test_a_press_refused_tells_the_pages_script_its_sentence(self):
        """A press sent by a page's script, which draws no page it is answered
        with, is told why each way a command refuses it, at the refusal's status."""

        Project.objects.create(name="Taken", slug="taken")
        reader = Principal("reader", "web", frozenset({Capability.READ}))
        refusals = {
            "the command refused it": (400, "/commands/project.create/", {"slug": "taken"}, None),
            "the form refused it": (400, "/commands/project.create/", {"name": ""}, None),
            "the account may not": (403, "/commands/project.create/", {}, reader),
            "no such command": (404, "/commands/example.missing/", {}, None),
            "the instance changed": (409, "/commands/project.create/?flow=example:gone", {}, None),
        }
        for refusal, (status, address, sent, principal) in refusals.items():
            press = {**self._create_payload(), **sent}
            as_principal = mock.patch("hq.platform.core.command_views.web_principal", return_value=principal)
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
        for field in within(self.client.get("/commands/project.create/"), "id", "hq-post"):
            if field.tag == "input":
                shared.appendlist(field.attrs["name"], field.attrs.get("value", ""))
        for spec in capability_registry():
            for form_class in (command_form_class(spec), command_form_class(spec, confirms=False)):
                form = form_class(shared)
                form.is_valid()
                posted = {error.params["field"] for error in form.submission_errors if error.params}
                with self.subTest(spec.name, confirms=CONFIRMATION in form.fields):
                    self.assertNotIn(CONFIRMATION, {*form.errors, *posted})

    def test_a_destructive_command_is_pressed_only_from_its_confirmation(self):
        """The shared form confirms every press, so a page's control for a
        destructive command opens the page that asks its confirmation, and a
        press that posts it straight from anywhere else cannot be declared."""

        from django.core.exceptions import ImproperlyConfigured

        from hq.platform.application.contracts import Effect
        from hq.platform.application.pages import PageAction

        for spec in capability_registry():
            if spec.effect is not Effect.DESTRUCTIVE:
                continue
            with self.subTest(spec.name):
                self.assertEqual(PageAction.command(spec.name, "example").method, "get")
                with self.assertRaises(ImproperlyConfigured):
                    PageAction.post(spec.name, "example")
                self.assertEqual(PageAction.post(spec.name, "example", confirms=True).method, "post")

    def test_result_redirect_is_bound_to_an_unguessable_session_token(self):
        response = self.client.post("/commands/project.create/", self._create_payload(slug="result-token"))
        query = parse_qs(urlsplit(response["Location"]).query)

        hidden = self.client.get("/commands/project.create/", {"result": "wrong"})
        shown = self.client.get("/commands/project.create/", {"result": query["result"][0]})

        self.assertIsNone(result_title(hidden))
        self.assertEqual(result_title(shown), "Result")

    def test_a_change_opened_for_one_record_goes_back_saying_what_it_did(self):
        """Where it was pressed (``next``), else the record's own page, never the form again."""

        project = Project.objects.create(name="Example", slug="example-back")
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


class CommandResultProjectionTests(SignedInTestCase):
    """A result is shown as what it says before it is shown as JSON."""

    def _run(self, name, payload, form_data):
        key = drawn_key(self.client.get(f"/commands/{name}/"), "data-command-form")
        with mock.patch("hq.platform.core.command_views.run_posted", return_value=Ran(payload)) as execute:
            response = self.client.post(
                f"/commands/{name}/",
                {**form_data, RETRY_KEY_FIELD: key},
                follow=True,
            )
        execute.assert_called_once()
        return response

    def test_facts_and_one_flat_list_become_a_grid_and_a_table(self):
        payload = {
            "ok": True,
            "name": "example.test",
            "resolver": "Example",
            "resolves": True,
            "answers": [
                {"name": "example.test", "type": "A", "value": "192.0.2.1"},
                {"name": "example.test", "type": "TXT", "value": "v=spf1 -all", "ttl": None},
            ],
        }

        response = self._run("lookup.name.read", payload, {"name": "example.test"})

        self.assertEqual(response.status_code, 200)
        # Each is labeled as a form labels its field, from the answer's declaration.
        self.assertEqual(
            {fact.label: fact.value for fact in response.context["result_facts"]},
            {"Name": "example.test", "Resolver": "Example", "Resolves": "yes"},
        )
        # Each heading is its column's label, then the sort control's mark,
        # its hover what the answer says of the field.
        (column,) = [
            column for column in response.context["result_sections"][0].table.columns if column.label == "Type"
        ]
        self.assertIn("record's type", column.title)
        self.assertIn("Type", [heading.split()[0] for heading in texts(response, "th")])
        # The list is a section of the result's own, named for it with its count.
        (heading,) = select(response, "id", "command-result-list-heading")
        self.assertEqual(heading.words.split(), ["Answers", "2"])
        self.assertEqual(result_title(response), "Result")
        # The form holds the name just asked, so the next lookup starts from it.
        (field,) = select(response, "name", "name")
        self.assertEqual(field.attrs.get("value"), "example.test")
        # The JSON is still there for anyone checking HQ against another tool,
        # closed because the answer is already on the page.
        (raw,) = select(response, "id", "command-result-json")
        self.assertNotIn("open", raw.attrs)
        self.assertIn('"resolver": "Example"', raw.words)

    def test_a_shape_the_rules_do_not_fit_shows_the_json_open(self):
        payload = {"ok": True, "nested": {"deep": [1, 2]}, "mixed": [{"a": 1}, {"b": {"c": 2}}]}

        response = self._run("lookup.name.read", payload, {"name": "example.test"})

        self.assertEqual(response.context["result_facts"], ())
        self.assertEqual(response.context["result_sections"], ())
        (raw,) = select(response, "id", "command-result-json")
        self.assertIn("open", raw.attrs)

    def test_the_projection_is_pure_and_keeps_column_order(self):
        from hq.platform.core.command_views import _result_projection

        missing = DoesNotApply().words
        facts, table = _result_projection(
            {"ok": True, "count": 2, "note": None, "rows": [{"b": 1, "a": 2}, {"c": 3}]}, {}, {}
        )

        self.assertEqual([(fact.label, fact.value) for fact in facts], [("Count", "2"), ("Note", missing)])
        self.assertEqual(tuple(column.label for column in table.columns), ("B", "A", "C"))
        self.assertEqual(cells(table), (("1", "2", missing), (missing, missing, "3")))

    def test_the_table_is_the_first_list_of_flat_records(self):
        """An empty list, an empty or nested record and plain values are no table."""

        from hq.platform.core.command_views import _result_projection

        _, table = _result_projection(
            {
                "none": [],
                "blank": [{}],
                "nested": [{"a": [1]}],
                "values": [1, 2],
                "first_rows": [{"a": 1}],
                "later_rows": [{"b": 2}],
            },
            {},
            {},
        )

        self.assertEqual(
            (table.label, tuple(column.label for column in table.columns), cells(table)),
            ("First rows", ("A",), (("1",),)),
        )
