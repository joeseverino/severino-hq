"""What a listen stream costs HQ: bounded by what it may name, and in
proportion to what changed. A stream is refused past its resources, a
resource is read again only when a table its read read was written, one pass
runs at a time, and an answer whose words moved with the clock alone is no
change. Opening, refusing and hearing through the door are ``test_listen``'s.
"""

import asyncio
import threading
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from hq.domains.projects.models import Project
from hq.platform.api.tests.doors import at_the_door
from hq.platform.application import agent_admission, agent_limits, agent_registry
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.freshness import Age, last_read
from hq.platform.application.moments import expiry_words, length, when
from hq.platform.core import ahead
from hq.platform.core.models import AuditLog

from ..listen import STREAMS
from .test_listen import AGENT, UPDATED, _listen, _run, _stored, listening

READ = "hq.platform.mcp.resources.read"
# Only how long a broken path takes to show it: a working one goes on at once.
PATIENCE = 20
NAMED = "hq://projects/example"
COUNTED = "hq://people"


class ListenWorkTests(TransactionTestCase):
    """TransactionTestCase because a stream's reads run on a pooled thread, as in production."""

    def setUp(self):
        at_the_door(self)
        agent_registry.observe(AGENT.principal())
        Project.objects.create(name="Example", slug="example")
        self.keeper = ahead.Keeper()
        self.keeper.turn()
        self.read = []
        self.lock = threading.Lock()

    def answer(self, uri, _principal):
        """A watched resource's answer, each read from the table it names, counted."""

        with self.lock:
            self.read.append(uri)
        if uri == COUNTED:
            return {"people": get_user_model().objects.count()}
        return {"name": Project.objects.get(slug="example").name}

    def reads_of(self, uri):
        with self.lock:
            return self.read.count(uri)

    def test_a_listen_naming_more_resources_than_a_stream_watches_is_refused_as_invalid_params(self):
        Project.objects.bulk_create(Project(name=f"Example {n}", slug=f"example-{n}") for n in range(17))
        asked = _listen(1, resourceSubscriptions=[f"hq://projects/example-{n}" for n in range(17)])

        async def steps(application):
            async with listening(application, AGENT, asked) as reply:
                return reply, await reply.message()

        reply, refused = _run(steps)

        self.assertEqual(refused["error"]["code"], -32602)
        self.assertFalse(reply.headers.get(b"content-type", b"").startswith(b"text/event-stream"), "no stream opened")
        self.assertEqual(agent_limits.limits().held(), 0, "a refused listen holds no stream")

    def test_a_write_to_a_table_no_watched_read_read_reads_nothing_again(self):
        asked = _listen(1, resourceSubscriptions=[NAMED, COUNTED])

        async def steps(application):
            async with listening(application, AGENT, asked) as reply:
                await reply.message()
                opened = self.reads_of(NAMED)
                add = lambda: get_user_model().objects.create(username="example-person")  # noqa: E731
                await asyncio.to_thread(_stored, self.keeper, add)
                updated = await reply.message()
            return opened, updated

        with mock.patch(READ, side_effect=self.answer):
            opened, updated = _run(steps)

        self.assertEqual(updated["params"]["uri"], COUNTED)
        self.assertEqual(self.reads_of(NAMED), opened, "the project was not read again for a write to the people")

    def test_an_answer_whose_words_moved_with_the_clock_alone_is_no_change(self):
        opened_at = timezone.now()
        moment = opened_at - timedelta(minutes=5)

        def answer(uri, principal):
            said = self.answer(uri, principal)
            if uri != NAMED:
                return said
            # Every way HQ words time against the clock: a moment, a reading's
            # last read and age, an expiry, and a length up to now.
            return {
                **said,
                "seen": when(moment),
                "read": last_read(moment),
                "age": Age("stale", at=moment, lead="Out of date").words,
                "expires": expiry_words(moment + timedelta(days=3)),
                "for": length(moment),
            }

        asked = _listen(1, resourceSubscriptions=[NAMED, COUNTED])

        async def steps(application):
            with frozen(opened_at):
                async with listening(application, AGENT, asked) as reply:
                    await reply.message()
                    (stream,) = STREAMS.open_streams()
                    was = stream.watched[NAMED]
                    both = lambda: (  # noqa: E731
                        Project.objects.filter(slug="example").update(name="Example"),
                        get_user_model().objects.create(username="example-person"),
                    )
                    # Two days on, every one of those words has moved.
                    with frozen(opened_at + timedelta(days=2)):
                        await asyncio.to_thread(_stored, self.keeper, both)
                        updated = await reply.message()
                    now = stream.watched[NAMED]
            return was, now, updated

        with mock.patch(READ, side_effect=answer):
            was, now, updated = _run(steps)

        self.assertGreater(self.reads_of(NAMED), 1, "read again, since a table it reads was written")
        self.assertEqual(updated["method"], UPDATED)
        self.assertEqual(updated["params"]["uri"], COUNTED, "only the count moved")
        self.assertEqual(now, was, "the project says what it said: only the clock moved")

    def test_a_change_heard_while_a_pass_reads_is_read_by_that_pass_never_beside_it(self):
        entered, release, folded = threading.Event(), threading.Event(), threading.Event()
        reading = {"now": 0, "most": 0}

        def answer(uri, principal):
            with self.lock:
                reading["now"] += 1
                reading["most"] = max(reading["most"], reading["now"])
                first_again = self.read.count(uri) == 1
                # Opened, then read again and found moved: the next is the fold.
                if self.read.count(uri) == 2:
                    folded.set()
            try:
                said = self.answer(uri, principal)
                if first_again:
                    entered.set()
                    release.wait(PATIENCE)
                return said
            finally:
                with self.lock:
                    reading["now"] -= 1

        asked = _listen(1, resourceSubscriptions=[NAMED])
        rename = lambda name: lambda: Project.objects.filter(slug="example").update(name=name)  # noqa: E731

        async def steps(application):
            async with listening(application, AGENT, asked) as reply:
                await reply.message()
                await asyncio.to_thread(_stored, self.keeper, rename("One"))
                await asyncio.to_thread(entered.wait, PATIENCE)
                await asyncio.to_thread(_stored, self.keeper, rename("Two"))
                # A pass asked for while one reads: it reads nothing beside it.
                await STREAMS.read_again()
                release.set()
                updated = await asyncio.wait_for(reply.message(), PATIENCE)
                # What the second rename owed is read by the pass under way before it ends.
                read_by_the_pass = await asyncio.to_thread(folded.wait, PATIENCE)
            return updated, read_by_the_pass

        with mock.patch(READ, side_effect=answer):
            updated, read_by_the_pass = _run(steps)

        self.assertEqual(updated["params"]["uri"], NAMED)
        self.assertTrue(read_by_the_pass, "the change heard during the pass was read by it")
        self.assertEqual(reading["most"], 1, "never two reads of a stream's resources at once")

    @override_settings(SEVERINO_AGENT_CALLS_PER_MINUTE=60, SEVERINO_AGENT_CALL_BURST=1)
    def test_a_read_again_spends_one_of_its_agents_calls_and_waits_for_its_rate(self):
        asked = _listen(1, resourceSubscriptions=[NAMED])
        rename = lambda name: lambda: Project.objects.filter(slug="example").update(name=name)  # noqa: E731

        async def steps(application):
            async with listening(application, AGENT, asked) as reply:
                await reply.message()
                # The first read again spends the one call the rate holds at once.
                await asyncio.to_thread(_stored, self.keeper, rename("One"))
                await asyncio.wait_for(reply.message(), PATIENCE)
                await asyncio.to_thread(_stored, self.keeper, rename("Two"))
                return await asyncio.wait_for(reply.message(), PATIENCE)

        # The rate's clock stands still until the read is refused, then a call's spacing passes.
        clock = {"now": 1000.0}
        recorded = agent_admission.record_limited

        def refused_then_later(**counted):
            recorded(**counted)
            clock["now"] += 1

        with (
            mock.patch(READ, side_effect=self.answer),
            mock.patch.object(agent_limits, "_LIMITS", agent_limits.Limits(lambda: clock["now"])),
            mock.patch.object(agent_admission, "record_limited", refused_then_later),
        ):
            updated = _run(steps)

        self.assertEqual(updated["params"]["uri"], NAMED, "read once its rate let it spend again")
        refused = AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__actor=AGENT.client)
        self.assertEqual(
            [row.metadata["reason"] for row in refused], ["rate_limited"], "counted as a call past its rate"
        )
