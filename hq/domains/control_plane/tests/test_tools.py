"""The tools page: a typed lookup is a GET, re-reading a stored answer a press."""

from datetime import UTC, datetime
from unittest import mock

from django.urls import reverse

from hq.platform.application.capabilities import Ran
from hq.platform.application.markup_testing import select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import SignedInTestCase

ADDRESS = "203.0.113.7"
SHOWN = f"/infrastructure/tools/?tab=dns&address={ADDRESS}"


class ToolsRefreshTests(SignedInTestCase):
    def test_a_get_never_asks_for_a_refresh(self):
        with mock.patch("hq.domains.control_plane.tool_views.run_capability", return_value=Ran({"ok": True})) as read:
            self.client.get(
                reverse("control_plane:tools"),
                {"tab": "dns", "address": ADDRESS, "refresh": "1"},
            )

        payloads = [call.args[1] for call in read.call_args_list]
        self.assertTrue(payloads)
        self.assertFalse(any(payload.get("refresh") for payload in payloads))

    def test_a_post_refreshes_and_returns_to_the_result(self):
        with mock.patch("hq.platform.core.writes.run_posted", return_value=Ran({"ok": True})) as run:
            response = self.client.post(
                reverse("address_look_up_again"), form_keyed({"address": ADDRESS, "next": SHOWN})
            )

        run.assert_called_once()
        self.assertEqual(run.call_args.args[2], {"address": ADDRESS, "refresh": True})
        self.assertRedirects(response, SHOWN, fetch_redirect_response=False)

    def test_a_refused_refresh_says_why_on_the_page_it_returns_to(self):
        refused = {"ok": False, "error": {"code": "forbidden", "message": "An example refusal."}}
        with mock.patch("hq.platform.core.writes.run_posted", return_value=Ran(refused)):
            response = self.client.post(
                reverse("address_look_up_again"), form_keyed({"address": ADDRESS, "next": SHOWN}), follow=True
            )

        self.assertIn("An example refusal.", [str(message) for message in response.context["messages"]])


def _sent(response, form):
    """What ``form`` sends: each named input and button inside it, by name."""

    return {
        element.attrs["name"]: element.attrs.get("value", "")
        for element in select(response, "name")
        if element.tag in {"input", "button"} and form in element.ancestors
    }


class ToolsFormTests(SignedInTestCase):
    """Each lookup is the shared form, asked by a GET whose fields are the query its link builds."""

    def _page(self, query, result):
        with mock.patch("hq.domains.control_plane.tool_views.run_capability", return_value=Ran(result)):
            return self.client.get(reverse("control_plane:tools"), query)

    def test_each_lookup_asks_by_get_with_what_was_asked(self):
        response = self._page({"tab": "dns", "name": "example.test", "address": ADDRESS}, {"ok": False})

        for field, value in (("name", "example.test"), ("address", ADDRESS)):
            with self.subTest(field=field):
                (control,) = select(response, "name", field)
                (form,) = (ancestor for ancestor in control.ancestors if ancestor.tag == "form")
                self.assertEqual(form.attrs["method"], "get")
                self.assertEqual(_sent(response, form), {"tab": "dns", field: value})
                (button,) = (element for element in select(response, "type", "submit") if form in element.ancestors)
                self.assertTrue(any("form-actions" in ancestor.classes for ancestor in button.ancestors))

    def test_a_stored_answer_is_read_again_by_a_post_of_the_address(self):
        stored = {
            "ok": True,
            "address": ADDRESS,
            "version": 4,
            "observed_at": datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
        }
        response = self._page({"tab": "dns", "address": ADDRESS}, stored)

        (button,) = select(response, "formaction", reverse("address_look_up_again"))
        self.assertEqual((button.attrs["name"], button.attrs["value"]), ("address", ADDRESS))
