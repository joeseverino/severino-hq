"""The account ``hq-host install`` hands HQ signs in as an operator, and only while HQ has none."""

import io
import json
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from hq.platform.application import roles
from hq.platform.application.role_choices import Role

PASSWORD = "correct-horse-battery"


def _handed(sent: object = None) -> dict:
    out = io.StringIO()
    text = "" if sent is None else json.dumps(sent)
    with patch("sys.stdin", io.StringIO(text)):
        call_command("first_operator", stdout=out)
    return json.loads(out.getvalue())


class FirstOperatorTests(TestCase):
    def test_the_first_account_signs_in_as_the_operator_and_no_other_is_made(self):
        self.assertTrue(_handed()["needed"])
        self.assertEqual(_handed({"name": "ana", "password": PASSWORD}), {"needed": False, "refused": []})
        self.assertEqual(_handed({"name": "eve", "password": PASSWORD}), {"needed": False, "refused": []})

        for name, signs_in in (("eve", False), ("ana", True)):
            self.client.post(reverse("login"), {"username": name, "password": PASSWORD})
            self.assertEqual("_auth_user_id" in self.client.session, signs_in, name)
        self.assertEqual(roles.role_of(self.client.get("/").wsgi_request.user), Role.OPERATOR)

    def test_an_account_hq_refuses_is_asked_for_again_with_every_reason(self):
        for sent, reasons in (
            ({"name": "ana maria", "password": "short"}, 2),
            ({"name": "", "password": PASSWORD}, 1),
        ):
            with self.subTest(sent["name"]):
                answer = _handed(sent)
                self.assertEqual((answer["needed"], len(answer["refused"])), (True, reasons), answer)

    def test_a_request_it_cannot_read_is_refused_without_its_password(self):
        with self.assertRaises(CommandError) as refused:
            _handed({"name": "ana", "password": [PASSWORD]})
        self.assertNotIn(PASSWORD, str(refused.exception))
