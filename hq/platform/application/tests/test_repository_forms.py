"""A form is what its workflow's file declares: sent with what the page holds,
opened again with it, and never drawn where HQ can't draw an input of it."""

import re

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.core import seeds
from hq.platform.core.example_estate.names import FORMS
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import sign_in

from ..plugin_testing import form_keyed

_NEW, _REMOVE = (
    reverse("control_plane:repository_form", args=("example/homelab", form)) for form in ("new-app", "remove-app")
)


class RepositoryFormTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.sets = cls.enterClassContext(seeds.shared("form-refused"))

    def test_a_form_starts_its_workflow_with_what_its_page_holds_and_a_box_left_clear_is_no(self):
        with self.sets.holding("form-refused") as owner:
            sign_in(self.client, owner)
            sends = {"name": "wiki", "image": "ghcr.io/example/wiki:2", "port": "90", "size": "large"}
            self.client.post(_NEW, form_keyed(sends), secure=True)
            started = OperationRequest.objects.filter(action=OperationRequest.Action.WRITE).latest("created_at")
            self.assertEqual(started.input["values"], {**sends, "public": "false"})

    def test_a_refused_form_opens_again_with_what_it_was_sent(self):
        with self.sets.holding("form-refused") as owner:
            sign_in(self.client, owner)
            page = self.client.get(
                reverse("jobs:workflow", args=("form:example/homelab/new-app/notes",)), secure=True, follow=True
            )
            again = re.search(rf"{_NEW}\?[^\s\"'>]+", page.content.decode())[0]
            fields = self.client.get(again.replace("&amp;", "&"), secure=True).context["form"]
            held = {name: fields[name].value() for name in ("name", "port", "public")}
            self.assertEqual(held, {"name": "notes", "port": "8090", "public": "true"})

    def test_an_app_is_removed_from_its_own_pages_by_its_folder(self):
        with self.sets.holding("form-refused") as owner:
            sign_in(self.client, owner)
            page = self.client.get(reverse("control_plane:service", args=("photos.example.com",)), secure=True)
            self.assertContains(page, f"{_REMOVE}?name=immich")
            page = self.client.get(reverse("control_plane:detail", args=("caddy-container",)), secure=True)
            self.assertContains(page, f"{_REMOVE}?name=caddy")
            self.assertNotContains(self.client.get(reverse("control_plane:services"), secure=True), _REMOVE)

    def test_a_form_with_an_input_hq_cannot_draw_says_which_and_starts_nothing(self):
        with self.sets.holding("form-refused") as owner:
            sign_in(self.client, owner)
            odd = {**FORMS[1]["inputs"][0], "name": "stage", "type": "environment"}
            amend(REPOSITORY_KIND, change={"forms": [{**FORMS[1], "inputs": [odd]}]}, repository="example/homelab")
            page = self.client.get(_REMOVE, secure=True)
            self.assertContains(page, "stage")
            self.assertNotContains(page, 'name="stage"')
            self.client.post(_REMOVE, form_keyed({"stage": "production"}), secure=True)
            self.assertFalse(OperationRequest.objects.filter(instance__key__contains="remove-app").exists())
