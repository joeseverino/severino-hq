"""What asking an outside service for JSON refuses, in its reader's own error, the same for each of them."""

import httpx2
from django.test import SimpleTestCase

from hq_sdk.outbound import OutsideService

from .network import Response, answering

URL = "https://api.example.test/things"
SERVICE = OutsideService("the example", RuntimeError)
LIMIT = 100


class OutsideServiceTests(SimpleTestCase):
    def ask(self, **asked):
        return SERVICE.ask(URL, timeout=5, limit=LIMIT, **asked).json_object()

    def test_an_answer_past_the_limit_or_no_json_object_is_refused_and_read_no_further(self):
        sent = []

        def endless():
            while True:
                sent.append(1)
                yield b" " * LIMIT

        for content, said in (
            (endless(), "The example's answer was too large."),
            (b"<html>", "The example's answer was not JSON."),
            (b"[]", "The example's answer was not a JSON object."),
        ):
            with (
                self.subTest(said),
                answering(lambda _request, content=content: Response(content=content)),
                self.assertRaisesMessage(RuntimeError, said),
            ):
                self.ask()
        self.assertLess(len(sent), 5)

    def test_one_that_cannot_be_reached_is_named_and_a_credential_sent_is_not(self):
        def refuses(request):
            raise httpx2.LocalProtocolError(f"Illegal header value {request.headers['X-Key']!r}")

        with (
            answering(refuses),
            self.assertLogs("severino.outside", "WARNING") as logged,
            self.assertRaises(RuntimeError) as raised,
        ):
            self.ask(headers={"X-Key": "example-held-value"})
        self.assertEqual(str(raised.exception), "Could not reach the example.")
        self.assertNotIn("example-held-value", "".join(logged.output))
