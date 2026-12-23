"""The tools page: a typed lookup is a GET, re-reading a stored answer a press."""

from datetime import UTC, datetime
from unittest import mock

from django.urls import reverse

from hq.platform.application.capabilities import Ran
from hq.platform.application.markup_testing import select
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import SignedInTestCase

ADDRESS = "203.0.113.7"
STORED = {"ok": True, "address": ADDRESS, "version": 4, "observed_at": datetime(2026, 1, 2, tzinfo=UTC).isoformat()}


class ToolsTests(SignedInTestCase):
    def page(self, **query):
        with mock.patch("hq.domains.control_plane.tool_views.run_capability", return_value=Ran(STORED)) as run:
            page = self.client.get(reverse("control_plane:tools"), {"tab": "dns", "address": ADDRESS, **query})
        return page, [call.args[1] for call in run.call_args_list]

    def test_a_lookup_is_asked_by_get_and_only_a_press_reads_a_stored_answer_again(self):
        page, asked = self.page(refresh="1")

        self.assertTrue(asked)
        self.assertFalse(any(payload.get("refresh") for payload in asked), "a GET never reaches out again")
        (typed,) = (control for control in select(page, "name", "address") if control.tag == "input")
        (form,) = (ancestor for ancestor in typed.ancestors if ancestor.tag == "form")
        self.assertEqual((form.attrs["method"], typed.attrs["value"]), ("get", ADDRESS))
        (again,) = select(page, "formaction", reverse("address_look_up_again"))
        self.assertEqual((again.attrs["name"], again.attrs["value"]), ("address", ADDRESS))

    def test_a_refresh_goes_back_to_the_result_and_says_a_refusal_there(self):
        shown = f"{reverse('control_plane:tools')}?tab=dns&address={ADDRESS}"
        refused = {"ok": False, "error": {"code": "forbidden", "message": "An example refusal."}}
        for answer, says in (({"ok": True}, False), (refused, True)):
            with (
                self.subTest(answer=answer),
                mock.patch("hq.platform.core.writes.run_posted", return_value=Ran(answer)) as run,
            ):
                response = self.client.post(
                    reverse("address_look_up_again"), form_keyed({"address": ADDRESS, "next": shown}), follow=True
                )

                self.assertEqual(run.call_args.args[2], {"address": ADDRESS, "refresh": True})
                self.assertRedirects(response, shown)
                said = [str(message) for message in response.context["messages"]]
                self.assertEqual("An example refusal." in said, says)
