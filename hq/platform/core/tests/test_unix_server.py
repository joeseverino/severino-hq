"""The private Unix listeners: who may bind one, who may call it, and what it leaves behind."""

import contextlib
import http.client
import os
import socket
import stat
import threading
from pathlib import Path
from unittest.mock import patch

import uvicorn
from django.test import SimpleTestCase

from hq.config import serve
from hq.platform.core import live, unix_server
from hq.platform.core.answering import ANSWERING
from hq.platform.core.unix_server import SocketRefused, private_listener
from hq_bridge import protocol
from hq_bridge.protocol import peer_uid

from .unix_serving import post, served, socket_directory


async def another(scope, receive, send):
    await send({"type": "http.response.start", "status": 201, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def hello(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": str(scope["server"][1]).encode()})


class PrivateListenerTests(SimpleTestCase):
    def setUp(self):
        manager = socket_directory()
        self.directory = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        self.path = self.directory / "bridge.sock"

    def bound(self, path: Path | str | None = None) -> socket.socket:
        listener, _ = private_listener(str(path or self.path))
        self.addCleanup(listener.close)
        return listener

    def test_the_socket_is_this_accounts_alone(self):
        self.bound()
        held = os.lstat(self.path)
        self.assertTrue(stat.S_ISSOCK(held.st_mode))
        self.assertEqual(stat.S_IMODE(held.st_mode), 0o600)
        self.assertEqual(held.st_uid, os.geteuid())

    def test_a_path_another_account_could_reach_or_replace_is_refused(self):
        def opened(mode):
            return lambda: self.directory.chmod(mode)

        def linked():
            (self.directory / "link").symlink_to(self.enterContext(socket_directory()))

        for case, arrange, path, said in (
            ("a directory not there", lambda: None, "absent/bridge.sock", "does not exist"),
            ("a linked directory", linked, "link/bridge.sock", "not a directory"),
            ("a path with a dot", lambda: None, "./bridge.sock", "absolute, normal path"),
            ("a path that climbs", lambda: None, "../x/bridge.sock", "absolute, normal path"),
            *(
                (oct(mode), opened(mode), "bridge.sock", "open to another account")
                for mode in (0o755, 0o750, 0o701, 0o720)
            ),
        ):
            with self.subTest(case):
                arrange()
                with self.assertRaisesMessage(SocketRefused, said):
                    self.bound(f"{self.directory}/{path}")
                self.assertFalse(self.path.exists())
                self.directory.chmod(0o700)
        with self.assertRaisesMessage(SocketRefused, "absolute, normal path"):
            self.bound("bridge.sock")
        with (
            patch.object(unix_server.os, "geteuid", return_value=os.geteuid() + 1),
            self.assertRaisesMessage(SocketRefused, "belongs to another account"),
        ):
            self.bound()

    def test_a_directory_roots_group_may_enter_and_no_more_is_served_in(self):
        lstat = os.lstat

        def rooted(path):
            held = lstat(path)
            return os.stat_result((*held[:5], 0, *held[6:])) if str(path) == str(self.directory) else held

        self.enterContext(patch.object(unix_server.os, "lstat", side_effect=rooted))
        for mode, served_in in ((0o710, True), (0o2710, True), (0o750, False), (0o711, False)):
            with self.subTest(oct(mode)):
                self.directory.chmod(mode)
                if served_in:
                    self.bound()
                else:
                    with self.assertRaisesMessage(SocketRefused, "open to another account"):
                        self.bound()

    def test_something_else_at_the_path_is_refused_and_left_alone(self):
        target = self.directory / "elsewhere.sock"
        self.bound(target)
        for case, put in (
            ("a file", lambda: self.path.write_text("kept")),
            ("a link to a socket", lambda: self.path.symlink_to(target)),
        ):
            with self.subTest(case):
                put()
                with self.assertRaisesMessage(SocketRefused, "not this account's socket"):
                    self.bound()
                self.assertEqual(
                    self.path.read_text() if case == "a file" else self.path.readlink(),
                    "kept" if case == "a file" else target,
                )
                self.path.unlink()
        self.assertTrue(target.exists())

    def test_a_socket_a_previous_run_left_is_replaced(self):
        first, _ = private_listener(str(self.path))
        first.close()
        self.assertTrue(self.path.exists())
        self.bound()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
            caller.connect(str(self.path))

    def test_the_kernel_names_the_peer_and_one_it_cannot_name_is_nobody(self):
        listener = self.bound()
        listener.setblocking(True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
            caller.connect(str(self.path))
            accepted, _ = listener.accept()
            self.addCleanup(accepted.close)
            self.assertEqual((peer_uid(accepted), peer_uid(caller)), (os.geteuid(), os.geteuid()))

        class Unreadable:
            def getsockopt(self, *args):
                raise OSError("not a socket")

        self.assertIsNone(peer_uid(Unreadable()))
        with patch.object(protocol.sys, "platform", "example-os"):
            self.assertIsNone(peer_uid(Unreadable()))


class ServingTests(SimpleTestCase):
    def setUp(self):
        manager = socket_directory()
        self.directory = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        self.path = self.directory / "bridge.sock"

    def test_this_account_is_served_on_a_unix_listener_and_the_socket_is_removed_after(self):
        with served(hello, self.path):
            # ASGI names a Unix listener with no port.
            self.assertEqual(post(self.path, "/"), (200, b"None"))
            self.assertEqual(stat.S_IMODE(os.lstat(self.path).st_mode), 0o600)
        self.assertFalse(self.path.exists())

    def test_a_server_that_stops_leaves_the_socket_a_later_server_bound(self):
        with contextlib.ExitStack() as retiring:
            retiring.enter_context(served(hello, self.path))
            with served(hello, self.path):
                retiring.close()
                self.assertEqual(post(self.path, "/"), (200, b"None"))
            self.assertFalse(self.path.exists())

    def test_a_web_started_beside_another_takes_its_socket_only_once_it_answers_for_hq(self):
        self.addCleanup(ANSWERING.begin)
        with served(hello, self.path):
            for answers, status in ((False, 200), (True, 201)):
                ANSWERING.wait()
                with self.subTest(answers=answers), served(another, self.path):
                    self.assertEqual(post(self.path, "/")[0], 200)
                    if answers:
                        ANSWERING.begin()
                    self.assertEqual(post(self.path, "/")[0], status)
                self.assertEqual(list(self.directory.iterdir()), [] if answers else [self.path])

    def test_another_accounts_connection_is_dropped_unheard(self):
        for answered in (os.geteuid() + 1, 0, None):
            with self.subTest(peer=answered), patch.object(unix_server, "peer_uid", return_value=answered):
                with (
                    served(hello, self.path),
                    self.assertLogs("severino.unix_server", "WARNING") as logs,
                    self.assertRaises((OSError, http.client.HTTPException)),
                ):
                    post(self.path, "/")
                self.assertIn("peer_refused", logs.output[0])

    def test_a_path_that_cannot_be_served_safely_stops_the_server_from_starting(self):
        self.directory.chmod(0o755)
        with self.assertRaises(SocketRefused), served(hello, self.path):
            self.fail("served on a directory another account can enter")


async def streaming(scope, receive, send):
    if scope["type"] == "lifespan":
        await answering(scope, receive, send)
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    async for said in live._pulses(""):
        await send({"type": "http.response.body", "body": said.encode(), "more_body": True})
    await send({"type": "http.response.body", "body": b""})


async def answering(scope, receive, send):
    if scope["type"] == "lifespan":
        while (await receive())["type"] != "lifespan.shutdown":
            await send({"type": "lifespan.startup.complete"})
        await send({"type": "lifespan.shutdown.complete"})
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


class ImageServerTests(SimpleTestCase):
    """The image's server takes its listener only from root, and says so once
    it answers for HQ; as it stops, it ends the streams it holds open."""

    def setUp(self):
        self.directory = self.enterContext(socket_directory())
        for patched in (
            patch.object(uvicorn.Config, "configure_logging"),
            patch.object(serve, "LISTENS_AT", ("127.0.0.1", 0)),
            patch.object(serve, "PROBE_SOCKET", str(self.directory / "ready.sock")),
        ):
            self.enterContext(patched)

    def run_until_stopped(self, server):
        """``server`` on a thread of its own, started; the thread, which ends as the server does."""

        started = threading.Event()
        startup = server.startup

        async def starting(sockets=None):
            try:
                await startup(sockets=sockets)
            finally:
                started.set()

        server.startup = starting
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        self.addCleanup(setattr, server, "should_exit", True)
        self.assertTrue(started.wait(30), "the server never started")
        return thread

    def test_a_stream_open_as_it_stops_ends_whole(self):
        self.addCleanup(setattr, ANSWERING, "ended", False)
        self.enterContext(patch.object(serve, "LAME_DUCK_SECONDS", 0))
        server = serve.Server(serve.config(streaming))
        thread = self.run_until_stopped(server)
        (address,) = (
            sock.getsockname() for each in server.servers for sock in each.sockets if sock.family == socket.AF_INET
        )
        with contextlib.closing(http.client.HTTPConnection(*address, timeout=30)) as caller:
            caller.request("GET", "/")
            response = caller.getresponse()
            response.readline()
            with self.assertNoLogs("uvicorn.error", "ERROR"):
                server.should_exit = True
                response.read()  # IncompleteRead for one cut short
                thread.join(30)

    def test_a_listener_from_any_account_but_root_is_refused_unheard_and_roots_is_served(self):
        self.addCleanup(ANSWERING.begin)
        self.enterContext(patch.object(serve, "HANDED_BY", os.geteuid() + 1))
        handoff = self.directory / "listener.sock"
        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        server = serve.Server(serve.config(answering), handoff=str(handoff))
        self.run_until_stopped(server)

        with (
            self.assertLogs("severino.serve", "WARNING") as logs,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender,
        ):
            sender.settimeout(30)
            sender.connect(str(handoff))
            # Refused unheard, the connection may close before it sends.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                socket.send_fds(sender, [b"x"], [listener.fileno()])
                sender.recv(1)

        self.assertIn("handoff_refused", logs.output[0])
        self.assertFalse([sock for each in server.servers for sock in each.sockets if sock.family == socket.AF_INET])

        answered = []
        ANSWERING.then(lambda: answered.append(True))
        with (
            patch.object(serve, "HANDED_BY", os.geteuid()),
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender,
        ):
            sender.settimeout(30)
            sender.connect(str(handoff))
            socket.send_fds(sender, [b"x"], [listener.fileno()])
            self.assertEqual((sender.recv(1), answered), (b"1", [True]))
        with contextlib.closing(http.client.HTTPConnection(*listener.getsockname(), timeout=30)) as caller:
            caller.request("GET", "/")
            self.assertEqual(caller.getresponse().status, 200)
