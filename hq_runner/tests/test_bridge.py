"""The worker reaches HQ only over a bridge socket it trusts, sends each action
as the bridge contract names it, and turns any answer the contract does not
allow into an error, never a value."""

import http.server
import json
import os
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, override
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hq_runner import contract
from hq_runner.bridge import Bridge, BridgeError


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class BridgeTestCase(unittest.TestCase):
    """A stand-in for HQ's bridge application on a real Unix socket."""

    answer: tuple[int, str, bytes] = (200, "application/json", b'{"ok": true, "operation": null}')

    def setUp(self):
        # A short path: a Unix socket's path is bounded (104 bytes on macOS).
        directory = Path(os.path.realpath(tempfile.mkdtemp(prefix="hqr-", dir="/tmp")))
        self.addCleanup(lambda: (self.socket.unlink(missing_ok=True), directory.rmdir()))
        directory.chmod(0o700)
        self.socket = directory / "bridge.sock"
        self.requests: list[dict[str, Any]] = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                parts = urlsplit(self.path)
                test.requests.append(
                    {"path": parts.path, "query": parse_qs(parts.query), "body": self.rfile.read(length)}
                )
                status, media, body = test.answer
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            @override
            def log_message(self, format, *args):
                """Print nothing: the server's request lines would fill the test's output."""

        server = _Server(str(self.socket), Handler)
        self.socket.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.bridge = Bridge(str(self.socket))

    def renew(self) -> None:
        self.bridge.renew("example-worker", "op-1", lease_seconds=120, progress={})


class CallTests(BridgeTestCase):
    def test_each_call_is_an_action_of_the_contract_with_the_query_it_takes_and_its_body(self):
        paths = json.loads(contract.PATH.read_text(encoding="utf-8"))["paths"]
        report = {"success": True, "observed_generation": 2, "message": ""}
        self.bridge.claim("example", profile="read", capabilities=("a:b", "c:d"), lease_seconds=120, attempt="a1")
        self.bridge.renew("example", "op-1", lease_seconds=120, progress={"events": []})
        self.bridge.report("example", "op-1", report)

        for sent in self.requests:
            taken = {each["name"]: each["required"] for each in paths[sent["path"]]["post"]["parameters"]}
            self.assertLessEqual(set(sent["query"]), set(taken))
            self.assertLessEqual({name for name, required in taken.items() if required}, set(sent["query"]))
        claim, renewal, reported = self.requests
        self.assertEqual(claim["query"]["capability"], ["a:b", "c:d"])
        self.assertEqual([json.loads(each["body"]) for each in (renewal, reported)], [{"events": []}, report])

    def test_anything_but_a_json_object_is_an_error_and_a_refusal_says_hqs_reason(self):
        refusal = b'{"title": "Bad", "status": 400, "detail": "Operation lease has expired."}'
        for answer, said in (
            ((400, "application/problem+json", refusal), "Operation lease has expired"),
            ((200, "text/html", b"<p>hi</p>"), ""),
            ((200, "application/json", b"[1]"), ""),
            ((200, "application/json", b"{"), ""),
        ):
            with self.subTest(answer=answer), self.assertRaisesRegex(BridgeError, said):
                self.answer = answer
                self.renew()


class TrustTests(BridgeTestCase):
    def test_a_socket_or_a_directory_another_account_may_open_is_refused(self):
        for path, mode, said in (
            (self.socket, 0o666, "mode is not 0600"),
            (self.socket.parent, 0o755, "open to another account"),
        ):
            kept = path.stat().st_mode
            path.chmod(mode)
            with self.subTest(said), self.assertRaisesRegex(BridgeError, said):
                self.renew()
            path.chmod(kept)
        self.assertEqual(self.requests, [])
        # As it was, the same socket is answered by this account.
        self.renew()
        self.assertEqual(len(self.requests), 1)

    def test_a_socket_answered_by_another_account_is_refused(self):
        # The kernel's answer for a peer of another account, as a socket
        # swapped in after the path was checked would give it, and a peer it
        # cannot name, which is a stranger too.
        for answered in (os.geteuid() + 1, None):
            with (
                self.subTest(peer=answered),
                patch("hq_runner.bridge.peer_uid", return_value=answered),
                self.assertRaisesRegex(BridgeError, "answered by another account"),
            ):
                self.renew()
        self.assertEqual(self.requests, [])

    def test_a_relative_or_unclean_path_is_refused(self):
        for path in ("bridge.sock", f"{self.socket.parent}/../{self.socket.parent.name}/bridge.sock"):
            with self.subTest(path=path), self.assertRaisesRegex(BridgeError, "absolute, clean"):
                Bridge(path).renew("example-worker", "op-1", lease_seconds=120, progress={})
