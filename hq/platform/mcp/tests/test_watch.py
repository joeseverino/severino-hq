"""The shell's watch: the address it asks for is the one HQ's template reads,
and each line says what moved."""

import asyncio
import json
import tempfile
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

import httpx2
from django.test import SimpleTestCase

from hq.platform import watch

from ..resources import record_template


class WatchTests(SimpleTestCase):
    def test_a_kind_and_identifier_are_the_address_hqs_template_reads(self):
        uri = watch.address("pull_requests", "example.app.12")

        self.assertEqual(record_template("pull_requests", "key").match(uri), {"key": "example.app.12"})
        self.assertEqual(watch.address(uri), uri)

    def test_a_line_says_each_value_that_moved_by_its_path(self):
        was = {"checks": "Checks running", "failures": {}, "title": "Example"}
        now = {"checks": "Checks failed", "failures": {"lint": {"step": "Check"}}, "title": "Example"}

        line = watch.said("hq://pull_requests/x", watch.moved(was, now))

        self.assertNotIn("\n", line)
        self.assertIn('checks="Checks failed"', line)
        self.assertIn('failures.lint={"step":"Check"}', line)
        self.assertNotIn("title", line)

    def test_it_listens_again_while_hq_is_away_and_ends_when_hq_refuses(self):
        away = httpx2.ConnectError("All connection attempts failed")
        read = {
            "resultType": "complete",
            "contents": [{"uri": "hq://hq", "text": "{}"}],
            "ttlMs": 0,
            "cacheScope": "private",
        }
        answers = iter(({"result": read}, away, away, {"error": {"code": -32602, "message": "Example refusal."}}))

        async def answer(_transport, request):
            said = next(answers)
            if isinstance(said, Exception):
                raise said
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": json.loads(request.content)["id"], **said})

        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", answer),
            mock.patch.object(watch, "AGAIN", 0),
            redirect_stderr(StringIO()) as told,
        ):
            ended = asyncio.run(
                watch.watch("https://hq.example.test", "example-watch", "hq://hq", directory=Path(directory))
            )

        self.assertEqual(ended, 1)
        self.assertIn("Example refusal.", told.getvalue())
        self.assertEqual(list(answers), [])
