"""The form is generated from the provider model, and validated by it.

Two properties matter and both are easy to lose. A provider added to the
registry must get a working create-and-edit page with nothing written for it;
and the form must never become a second opinion about what is valid.

Hostnames here are under example.com. This repository is public, and a fixture
is documentation whether or not it was meant to be.
"""

from typing import Annotated

from django.test import TestCase
from django.urls import reverse
from django.utils.datastructures import MultiValueDict
from pydantic import TypeAdapter

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.application.infrastructure import AUTHORED_KINDS
from hq.platform.application.markup_testing import all_elements, text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import declare, managing_everything, operator

from ..provider_forms import spec_form_class

REWRITE = {"domain": "app.example.com", "answer": "10.0.0.10"}
PROXY = {
    "domain_names": "app.example.com\nwww.example.com",
    "forward_scheme": "http",
    "forward_host": "10.0.0.10",
    "forward_port": "8000",
}


def _as_posted(page: str) -> dict[str, list[str]]:
    """What a browser submits from the page's form, touching nothing."""

    posted: dict[str, list[str]] = {}
    shown = all_elements(page)
    for element in shown:
        if not any(ancestor.tag == "form" and "form" in ancestor.classes for ancestor in element.ancestors):
            continue
        name = element.attrs.get("name")
        if not name or element.tag not in {"input", "textarea", "select"}:
            continue
        values = _submitted(element, shown)
        posted.setdefault(name, []).extend(values)
    return posted


def _submitted(element, shown) -> list[str]:
    if element.tag == "select":
        return [
            option.attrs.get("value", "")
            for option in shown
            if option.tag == "option" and "selected" in option.attrs and any(a is element for a in option.ancestors)
        ]
    if element.tag == "textarea":
        # A browser drops the newline that opens a textarea's text.
        return [element.text.removeprefix("\n")]
    if element.attrs.get("type") in {"checkbox", "radio"} and "checked" not in element.attrs:
        return []
    if element.attrs.get("type") in {"submit", "button"}:
        return []
    return [element.attrs.get("value", "")]


class ValidationOwnershipTests(TestCase):
    """The model decides what is valid. The form only collects it."""

    def test_a_model_rule_no_widget_could_express_is_still_enforced(self):
        """`extra="forbid"` and cross-field rules live only in pydantic.

        A form that validated on its own would accept this and hand the API a
        payload the same code rejects, which is the drift these tests exist to
        prevent.
        """
        form = spec_form_class("npm.proxy_host")({**PROXY, "forward_port": "70000"})

        self.assertFalse(form.is_valid())
        self.assertIn("forward_port", form.errors)


class ResourceFormViewTests(TestCase):
    """The web write goes through the same use case the API and MCP call."""

    def setUp(self):
        managing_everything()
        self.user = operator(self.client)

    def test_a_record_is_added_under_a_name_hq_derives_then_changed_for_the_controller_to_reapply(self):
        create = reverse("control_plane:create") + "?kind=adguard.rewrite"
        self.assertNotContains(self.client.get(create), "Name in HQ")

        added = self.client.post(create, form_keyed({**REWRITE}), follow=True)

        created = ManagedResource.objects.get()
        self.assertRedirects(added, reverse("control_plane:detail", kwargs={"key": created.key}))
        self.assertIn("Added “app.example.com at 10.0.0.10”", text(added))
        self.assertEqual((created.key, created.spec, created.enabled), ("app-example-com-dns", REWRITE, True))
        # Left blank, the next topology import would read it as a change.
        self.assertTrue(created.desired_fingerprint)

        edit = reverse("control_plane:edit", kwargs={"key": created.key})
        self.assertContains(self.client.get(edit), "old name stops resolving")
        renamed = {"domain": "renamed.example.com", "answer": "10.0.0.11"}
        changed = self.client.post(edit, form_keyed({"enabled": "on", **renamed}), follow=True)

        resource = ManagedResource.objects.get()
        self.assertIn("Updated “renamed.example.com at 10.0.0.11”", text(changed))
        self.assertEqual((resource.key, resource.spec), (created.key, renamed))
        self.assertEqual(resource.generation, created.generation + 1)

    def test_an_invalid_spec_writes_nothing_and_says_why(self):
        response = self.client.post(
            reverse("control_plane:create") + "?kind=adguard.rewrite",
            form_keyed(
                {
                    "domain": "app.example.com",
                    "answer": "",
                }
            ),
        )

        self.assertContains(response, "This field is required", status_code=400)
        self.assertFalse(ManagedResource.objects.exists())

    def test_a_taken_name_is_worked_around_rather_than_refused(self):
        """The name is HQ's own bookkeeping, so a clash is not the operator's
        problem. A create never stops to demand a different value for a field
        that is not shown and does not matter.
        """
        declare("app-example-com-dns", "adguard.rewrite", REWRITE)

        self.client.post(
            reverse("control_plane:create") + "?kind=adguard.rewrite",
            form_keyed({**REWRITE, "answer": "10.0.0.99"}),
        )

        self.assertTrue(ManagedResource.objects.filter(key="app-example-com-dns-2").exists())

    def test_choosing_a_kind_lists_the_providers_that_stand_on_their_own(self):
        """Every kind except those a provider says belong somewhere else.

        A public DNS record is only meaningful inside a zone, and offered here
        it would have to open by asking which domain: the one question the
        page it belongs on has already answered. The provider declares that, so
        this page never grows a hand-maintained list of exclusions.
        """

        response = self.client.get(reverse("control_plane:create"))

        self.assertEqual(response.status_code, 200)
        for kind, provider in PROVIDERS.items():
            with self.subTest(kind=kind):
                if provider.created_from:
                    self.assertNotContains(response, kind)
                else:
                    self.assertContains(response, kind)

    def test_every_kind_draws_its_create_form(self):
        """Each kind's create page draws, its routine knobs are the ones it
        declares, and each default posted as drawn is one its model takes, or
        no record of the kind could be saved untouched.

        The registry is the list, so a kind added later is held to it too.
        """

        for kind in AUTHORED_KINDS:
            provider = PROVIDERS[kind]
            with self.subTest(kind=kind):
                response = self.client.get(reverse("control_plane:create"), {"kind": kind})
                form_class = spec_form_class(kind)
                form = form_class()

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    {field.name for field in form.advanced}, set(provider.advanced_fields) & set(form.fields)
                )
                for name, model_field in provider.spec_type.model_fields.items():
                    if model_field.is_required():
                        continue
                    drawn = form_class(MultiValueDict(_as_posted(f'<form class="form">{form[name]}</form>')))
                    drawn.is_valid()
                    self.assertNotIn(name, drawn.errors)
                    if (value := drawn.cleaned_data[name]) is not None:
                        TypeAdapter(Annotated[model_field.annotation, model_field]).validate_python(value)

    def test_a_refused_save_rerenders_the_form_with_the_reason(self):
        from hq.platform.application.adoption import write_gap
        from hq.platform.core.testing import connection

        connection("adguard", manages=False)
        gap = write_gap("adguard.rewrite", {})

        response = self.client.post(
            reverse("control_plane:create") + "?kind=adguard.rewrite",
            form_keyed({**REWRITE}),
        )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertContains(response, gap.refusal, status_code=response.status_code)
        self.assertFalse(ManagedResource.objects.exists())

    def test_creating_a_kind_that_needs_material_goes_on_to_upload_it(self):
        declare(
            "example-npm-target",
            "tls.delivery_target",
            {"kind": "npm", "connection_ref": "example-npm", "name": "example-proxy"},
        )
        response = self.client.post(
            reverse("control_plane:create") + "?kind=tls.uploaded_certificate",
            form_keyed({"certificate_name": "app.example.com", "install_on": ["example-npm"]}),
        )

        key = ManagedResource.objects.get(kind="tls.uploaded_certificate").key
        self.assertRedirects(
            response, reverse("control_plane:upload_certificate", kwargs={"key": key}), fetch_redirect_response=False
        )


class HeldChoiceTests(TestCase):
    """A menu drawn from live readings, which lag a record or miss it, still offers what the record holds.

    Without it the select shows nothing chosen, or posts its first option: a
    change of connection or machine nobody asked for.
    """

    def test_an_edit_posted_as_it_was_drawn_saves_what_the_record_held(self):
        managing_everything()
        operator(self.client)
        spec = {"connection_ref": "example-portainer", "host": "example-host", "name": "web"}
        declare("web-container", "portainer.container", spec)
        url = reverse("control_plane:edit", kwargs={"key": "web-container"})

        response = self.client.post(url, _as_posted(self.client.get(url).content.decode()))

        self.assertEqual(response.status_code, 302)
        saved = ManagedResource.objects.get().spec
        self.assertEqual({name: saved.get(name) for name in spec}, spec)
