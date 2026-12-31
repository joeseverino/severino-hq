"""A listen stream (``subscriptions/listen``) through the door: opened under
the brake a tool call is under, told when its agent's tools change and when a
resource it watches changes, carrying only what HQ publishes, holding no
thread, and ended by its token's expiry and its agent's limit. What the brakes hold back once it is open is
``test_listen_bus``'s.
"""

import asyncio
import contextlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from hq.domains.projects.models import Project
from hq.platform.api.tests.doors import AGENT_ADDRESS, MCP_HOST, Caller, at_the_door, mcp_application
from hq.platform.api.tests.tokens import ISSUER, _token
from hq.platform.application import agent_limits, agent_registry, linked_accounts, roles
from hq.platform.application.agent_access import AGENTS_PAUSED
from hq.platform.application.agent_admission import admit
from hq.platform.application.role_choices import Role
from hq.platform.core import ahead
from hq.platform.core.answering import ANSWERING
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.testing import GROUPS_GIVE_ROLES, operator, resolving

PAUSED = "hq.platform.application.agent_access.paused_interfaces"
AGENT = Caller("example-agent", "read")
OTHER = Caller("example-other", "read")
PERSON = "example-person"
MODERN = "2026-07-28"
LISTEN = "subscriptions/listen"
LIST_CHANGED = "notifications/tools/list_changed"
UPDATED = "notifications/resources/updated"
ACKNOWLEDGED = "notifications/subscriptions/acknowledged"
SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"


def _listen(ident, **notifications):
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    return {
        "jsonrpc": "2.0",
        "id": ident,
        "method": LISTEN,
        "params": {"notifications": notifications or {"toolsListChanged": True}, "_meta": meta},
    }


class Reply:
    """What the door sends one request, read a message at a time as it arrives."""

    def __init__(self, sent: asyncio.Queue) -> None:
        self._sent = sent
        self.status = 0
        self.headers: dict[bytes, bytes] = {}
        self._buffer = b""
        self._json = False
        self.ended = False

    async def message(self) -> dict | None:
        """The next JSON-RPC message, or None once the response has ended."""

        while True:
            frame = self._frame()
            if frame is not None:
                return frame
            if self.ended:
                return None
            sent = await self._sent.get()
            if sent["type"] == "http.response.start":
                self.status = sent["status"]
                self.headers = dict(sent["headers"])
                self._json = self.headers.get(b"content-type", b"").startswith(b"application/json")
                continue
            self._buffer += sent.get("body", b"")
            self.ended = not sent.get("more_body", False)

    async def rest(self) -> list[dict]:
        messages = []
        while (message := await self.message()) is not None:
            messages.append(message)
        return messages

    def sent_before_leaving(self) -> list[dict]:
        """Every message the door sent before its request ended, once it has."""

        while not self._sent.empty():
            sent = self._sent.get_nowait()
            if sent["type"] == "http.response.body":
                self._buffer += sent.get("body", b"")
        messages = []
        while (frame := self._frame()) is not None:
            messages.append(frame)
        return messages

    def _frame(self) -> dict | None:
        if self._json:
            if not self.ended or not self._buffer:
                return None
            body, self._buffer = self._buffer, b""
            return json.loads(body)
        while b"\r\n\r\n" in self._buffer:
            event, self._buffer = self._buffer.split(b"\r\n\r\n", 1)
            data = [line[len(b"data: ") :] for line in event.split(b"\r\n") if line.startswith(b"data: ")]
            if data:
                return json.loads(b"".join(data))
        return None


def _grant_changes(caller):
    """``caller``'s next token, granted one permission more, admitted on a thread of its own as the door admits one."""

    with connections_of_its_own():
        agent_registry.observe(replace(caller, scope=f"{caller.scope} write_projects").principal())


def _stored(keeper, write):
    """``write`` committed, and the keeper's pass that finds it, on a thread of its own as the keeper runs."""

    with connections_of_its_own():
        write()
        keeper.turn()


def _role_changes(user, role):
    """``user``'s role resolved afresh at a sign-in, on a thread of its own as a request runs."""

    with connections_of_its_own():
        user.refresh_from_db()
        roles.assign(user, role)


@contextlib.asynccontextmanager
async def listening(application, caller, body, **claims):
    """One listen request to ``application`` with ``caller``'s token, its reply read as it streams; the client leaves on exit."""

    raw = json.dumps(body).encode()
    sent: asyncio.Queue = asyncio.Queue()
    gone = asyncio.Event()
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        await sent.put(message)

    headers = {
        "host": MCP_HOST,
        "authorization": replace(caller, claims=caller.claims | claims).bearer()["Authorization"],
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": MODERN,
        "mcp-method": body["method"],
    }
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/mcp/",
        "raw_path": b"/api/mcp/",
        "root_path": "",
        "query_string": b"",
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
        "client": (AGENT_ADDRESS, 50000),
        "server": (MCP_HOST, 80),
    }
    # The group waits for the application to finish once the client has left,
    # and raises what it raised.
    async with asyncio.TaskGroup() as group:
        group.create_task(application(scope, receive, send))
        try:
            yield Reply(sent)
        finally:
            gone.set()


class _Pool(ThreadPoolExecutor):
    """The loop's default executor, as asyncio makes it, knowing which of its work is submitted and not yet returned."""

    def __init__(self) -> None:
        super().__init__(thread_name_prefix="asyncio")
        self.holding: set[object] = set()

    def submit(self, fn, /, *args, **kwargs):
        work = object()
        self.holding.add(work)

        def run():
            try:
                return fn(*args, **kwargs)
            finally:
                self.holding.discard(work)

        return super().submit(run)


def _run(steps):
    sessions, application = mcp_application()

    async def run():
        async with sessions.run():
            return await steps(application)

    return async_to_sync(run)()


class ListenStreamTests(TransactionTestCase):
    """TransactionTestCase because a stream's brakes are asked on a pooled thread, as in production."""

    def setUp(self):
        at_the_door(self)
        # Each agent seen once, so its next token's grant is a change.
        for caller in (AGENT, OTHER):
            agent_registry.observe(caller.principal())

    def test_a_stream_opens_with_its_ack_and_hears_only_its_own_agents_tools_change(self):
        async def steps(application):
            async with (
                listening(application, AGENT, _listen(7)) as reply,
                listening(application, OTHER, _listen(2)) as other,
            ):
                ack, _ = await reply.message(), await other.message()
                await asyncio.to_thread(_grant_changes, AGENT)
                changed = await reply.message()
            return reply, ack, changed, other.sent_before_leaving()

        reply, ack, changed, other = _run(steps)

        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.headers.get(b"x-accel-buffering"), b"no", "a proxy passes the stream on as it comes")
        for message, method in ((ack, ACKNOWLEDGED), (changed, LIST_CHANGED)):
            self.assertEqual((message["method"], message["params"]["_meta"][SUBSCRIPTION_ID]), (method, 7))
        self.assertNotIn(LIST_CHANGED, [message.get("method") for message in other])

    def test_a_role_change_reaches_only_the_streams_of_that_persons_agents(self):
        self.enterContext(GROUPS_GIVE_ROLES)
        person = operator()
        linked_accounts.bind_sign_in(person, linked_accounts.sign_in_subject(ISSUER, PERSON))
        roles.assign(person, Role.VIEWER)
        claims = {"sub": PERSON, **resolving(Role.VIEWER)}
        assistant = Caller("example-assistant", "read write_projects", claims)

        async def steps(application):
            async with (
                listening(application, assistant, _listen(1)) as theirs,
                listening(application, AGENT, _listen(2)) as other,
            ):
                await theirs.message(), await other.message()
                await asyncio.to_thread(_role_changes, person, Role.OPERATOR)
                changed = await theirs.message()
            return changed, other.sent_before_leaving()

        changed, other = _run(steps)

        self.assertEqual(changed["method"], LIST_CHANGED)
        self.assertNotIn(LIST_CHANGED, [message.get("method") for message in other])

    def test_the_ack_honors_only_what_hq_publishes(self):
        asked = {
            "toolsListChanged": True,
            "promptsListChanged": True,
            "resourcesListChanged": True,
            "resourceSubscriptions": ["hq://approvals"],
        }

        async def steps(application):
            async with listening(application, AGENT, _listen(1, **asked)) as reply:
                return await reply.message()

        ack = _run(steps)

        self.assertEqual(
            ack["params"]["notifications"], {"toolsListChanged": True, "resourceSubscriptions": ["hq://approvals"]}
        )

    def test_a_stored_change_reaches_the_stream_watching_what_it_changed(self):
        Project.objects.create(name="Example", slug="example")
        Project.objects.create(name="Other", slug="other")
        keeper = ahead.Keeper()
        keeper.turn()
        watched = {"resourceSubscriptions": ["hq://projects/example"]}
        untouched = {"resourceSubscriptions": ["hq://projects/other"]}

        async def steps(application):
            async with (
                listening(application, AGENT, _listen(1, **watched)) as watching,
                listening(application, OTHER, _listen(2, **untouched)) as other,
            ):
                await watching.message(), await other.message()
                rename = lambda: Project.objects.filter(slug="example").update(name="Renamed")  # noqa: E731
                await asyncio.to_thread(_stored, keeper, rename)
                updated = await watching.message()
                (slot,) = agent_limits.limits().streams(AGENT.client)
            return updated, other.sent_before_leaving(), slot

        updated, other, slot = _run(steps)

        self.assertEqual(updated["method"], UPDATED)
        self.assertEqual(updated["params"]["uri"], "hq://projects/example")
        self.assertEqual(updated["params"]["_meta"][SUBSCRIPTION_ID], 1)
        self.assertNotIn(UPDATED, [message.get("method") for message in other], "its answer did not move")
        self.assertEqual(slot.watching, ("hq://projects/example",))
        self.assertIsNotNone(slot.last_changed("hq://projects/example"), "the Agents page says when it last changed")

    def test_a_listen_refused_at_open_says_why_and_opens_and_holds_no_stream(self):
        Project.objects.bulk_create(Project(name=f"Example {n}", slug=f"example-{n}") for n in range(17))
        too_many = {"resourceSubscriptions": [f"hq://projects/example-{n}" for n in range(17)]}
        for case, asked, paused, says in (
            ("a resource the caller may not read", {"resourceSubscriptions": ["hq://audit/1"]}, (), {}),
            ("more resources than a stream watches", too_many, (), {"rpc": -32602}),
            ("an agent paused", {}, ("mcp", "api"), {"code": AGENTS_PAUSED.code, "said": AGENTS_PAUSED.said}),
        ):

            async def steps(application, asked=asked):
                async with listening(application, AGENT, _listen(1, **asked)) as reply:
                    return reply, await reply.message()

            with self.subTest(case), mock.patch(PAUSED, return_value=frozenset(paused)):
                reply, message = _run(steps)

                error = message["error"]
                said = {"rpc": error["code"], "said": error["message"], "code": (error.get("data") or {}).get("code")}
                self.assertLessEqual(says.items(), said.items())
                self.assertFalse(reply.headers.get(b"content-type", b"").startswith(b"text/event-stream"))
                self.assertEqual(agent_limits.limits().held(), 0)

    @override_settings(SEVERINO_API_LEEWAY_SECONDS=0)
    def test_a_stream_ends_when_its_token_expires(self):
        async def steps(application):
            # A token that expires once the stream is open: the stream ends on its own, with no client leaving.
            async with listening(application, AGENT, _listen(3), exp=timezone.now() + timedelta(seconds=2)) as reply:
                async with asyncio.timeout(20):
                    return await reply.rest()

        messages = _run(steps)

        closing = messages[-1]
        self.assertEqual(closing["id"], 3)
        self.assertEqual(closing["result"]["_meta"][SUBSCRIPTION_ID], 3)
        # As long as the admission would take the token, its clock skew included.
        with override_settings(SEVERINO_API_LEEWAY_SECONDS=30):
            admitted = admit(_token(exp=2_000_000_000, scope="read"), interface="mcp", source="")
            self.assertEqual(admitted.admitted_until, 2_000_000_030)

    def test_the_streams_end_with_their_closing_frame_as_hq_stops_serving(self):
        self.addCleanup(setattr, ANSWERING, "ended", False)

        async def steps(application):
            async with asyncio.timeout(20), listening(application, AGENT, _listen(3)) as reply:
                await reply.message()
                ANSWERING.end()
                async with listening(application, AGENT, _listen(4)) as late:
                    return await reply.rest(), await late.rest()

        opened, late = _run(steps)

        self.assertEqual((opened[-1]["id"], late[-1]["id"]), (3, 4))
        self.assertEqual(opened[-1]["result"]["_meta"][SUBSCRIPTION_ID], 3)

    def test_an_open_stream_holds_no_thread(self):
        pool = _Pool()

        async def threads_with(application, count):
            async with contextlib.AsyncExitStack() as streams:
                for ident in range(count):
                    reply = await streams.enter_async_context(listening(application, AGENT, _listen(ident)))
                    await reply.message()
                return set(threading.enumerate()) - set(pool._threads), len(pool.holding)

        async def steps(application):
            # A first stream warms the threads every stream shares.
            await threads_with(application, 1)
            return await threads_with(application, 1), await threads_with(application, 4)

        sessions, application = mcp_application()

        async def run():
            asyncio.get_running_loop().set_default_executor(pool)
            async with sessions.run():
                return await steps(application)

        # Served as production serves it: an event loop with no synchronous caller above it.
        (one, _), (four, held) = asyncio.run(run())

        # Which threads, never how many: a thread the process ends elsewhere under load is no stream's.
        self.assertEqual(four - one, set(), "three more open streams hold no thread more")
        # The pool starts a worker whenever none has yet marked itself idle, so
        # what it holds is its work still running, never its workers.
        self.assertEqual(held, 0, "four open streams hold no pooled thread")

    @override_settings(SEVERINO_AGENT_STREAMS_AT_ONCE=1)
    def test_an_agent_past_its_streams_is_refused_and_another_agent_is_not(self):
        async def steps(application):
            async with listening(application, AGENT, _listen(1)) as first:
                await first.message()
                async with (
                    listening(application, AGENT, _listen(2)) as second,
                    listening(application, OTHER, _listen(3)) as other,
                ):
                    refused, opened = await second.message(), await other.message()
                    held = agent_limits.limits().listening(AGENT.client)
            return refused, opened, held

        refused, opened, held = _run(steps)

        self.assertEqual(refused["error"]["data"]["code"], "too_many_calls")
        self.assertGreater(refused["error"]["data"]["retry_after"], 0)
        self.assertEqual(opened["method"], ACKNOWLEDGED)
        self.assertEqual(held, 1, "the refused stream holds none of its agent's streams")
        self.assertEqual(agent_limits.limits().held(), 0, "a closed stream gives its slot back")
