"""Derived answers asked again as their inputs change, ahead of the next request."""

import contextlib
import itertools
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from django.contrib.auth.models import update_last_login
from django.contrib.sessions.backends.db import SessionStore
from django.db import connection, transaction
from django.http import StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from hq.platform.application import answer_clock, derivations, passes
from hq.platform.application.agent_registry import TOUCH_INTERVAL, observe
from hq.platform.application.cadence import recently_used
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.derivations import counting, derive_ahead
from hq.platform.application.hq_context.work_part import pass_costs
from hq.platform.application.projection import projection_scope, read_once, seeded
from hq.platform.application.roles import assign
from hq.platform.application.security import (
    API_INTERFACE,
    CONTROLLER_INTERFACE,
    JOB_INTERFACE,
    MCP_INTERFACE,
    WEB_INTERFACE,
    Principal,
)
from hq.platform.application.tailnet import Device
from hq.platform.core import ahead
from hq.platform.core.bindings import operation_context
from hq.platform.core.demo_mode import demo_scope, showing_demo
from hq.platform.core.duties import Duty
from hq.platform.core.middleware import RequestContextMiddleware, request_operation
from hq.platform.core.models import AgentDevice, AgentIdentity, UpstreamReading
from hq.platform.core.testing import operator

from .test_derivations import declared

READING = "core.UpstreamReading"
MOMENT = datetime(2026, 1, 1, 18, 0, tzinfo=UTC)
# The doors no person waits at.
MACHINES = (MCP_INTERFACE, API_INTERFACE, JOB_INTERFACE, CONTROLLER_INTERFACE)


def _readings() -> int:
    return UpstreamReading.objects.count()


def _write(key: str = "one") -> None:
    UpstreamReading.objects.create(key=key, value={}, observed_at=MOMENT)


class Remembering(SimpleTestCase):
    """Each question asked as a page asks it, and none remembered from before."""

    def setUp(self):
        derivations.forget()
        self.addCleanup(derivations.forget)
        self.enterContext(request_operation("/", operation_id="example-page"))


class AskedAgainTests(Remembering, TestCase):
    def test_what_an_agent_a_job_or_the_controller_asks_is_derived_as_it_asks(self):
        for door, kept in ((WEB_INTERFACE, 1), *((each, 0) for each in MACHINES)):
            with (
                self.subTest(door),
                declared("test.ahead.door", reads=(READING,)) as (register, _calls),
                operation_context(interface=door, actor="example", operation="test.read"),
            ):
                count = register(_readings)
                with projection_scope():
                    count()
                _write(door)
                self.assertEqual(len(derive_ahead()), kept)
                with projection_scope():
                    self.assertEqual(count(), _readings())
                derivations.forget()

    def test_a_question_a_request_asked_is_derived_once_however_many_writes_landed_on_its_table(self):
        with declared("test.ahead.count", reads=(READING,)) as (register, calls):
            count = register(_readings)
            with projection_scope():
                self.assertEqual(count(), 0)
            for key in ("a", "b", "c"):
                _write(key)

            self.assertEqual(derive_ahead(), ["test.ahead.count"])
            derive_ahead()
            with projection_scope(), counting() as (ran, served):
                self.assertEqual(count(), 3)

        self.assertEqual((dict(ran), served["test.ahead.count"]), ({}, 1))
        self.assertEqual(len(calls), 2)

    def test_hq_says_what_its_passes_cost_and_never_what_a_page_derived_for_itself(self):
        self.enterContext(mock.patch.object(passes, "PASSES", passes.Passes()))
        with (
            declared("test.ahead.inner", reads=(READING,)) as (register_inner, _),
            declared("test.ahead.outer", reads=(READING,)) as (register_outer, _calls),
        ):
            inner = register_inner(_readings)
            outer = register_outer(lambda: inner() > 0)
            _write("first")
            with projection_scope():
                outer()
            self.assertEqual(pass_costs()["count"], 0)
            for key in ("a", "b"):
                _write(key)
                with passes.PASSES.counted():
                    derive_ahead()

        found, over = passes.PASSES.last_hour()
        self.assertEqual(
            {name: (each.times, each.same) for name, each in found.answers.items()},
            {"test.ahead.outer": (2, 2), "test.ahead.inner": (2, 0)},
        )
        self.assertLessEqual(sum(each.cpu for each in found.answers.values()), found.cpu)
        self.assertLess(over, passes.KEPT)
        self.assertEqual(pass_costs()["count"], 2)
        # An hour on, they are no longer counted.
        with mock.patch.object(passes, "monotonic", return_value=passes.monotonic() + passes.KEPT.total_seconds()):
            self.assertEqual(pass_costs()["count"], 0)

    def test_it_is_asked_as_it_was_first_asked(self):
        def reading(suffix):
            return (showing_demo(), read_once("example.seed", lambda: "unseeded"), suffix, _readings())

        with declared("test.ahead.context", reads=(READING,), vary=lambda suffix: (suffix, showing_demo())) as (
            register,
            _calls,
        ):
            read = register(reading)
            with demo_scope(showing=True), projection_scope({"example.seed": "seeded"}):
                self.assertEqual(seeded(), {"example.seed": "seeded"})
                read("x")
            _write()

            derive_ahead()
            with demo_scope(showing=True), projection_scope(), counting() as (ran, _served):
                found = read("x")

        self.assertEqual(found, (True, "seeded", "x", 1))
        self.assertEqual(dict(ran), {})

    def test_a_question_asked_ahead_reads_nothing_the_request_read(self):
        with declared("test.ahead.apart", reads=(READING,)) as (register, _calls):
            read = register(lambda: read_once("example.memo", _readings))
            with projection_scope():
                read()
                _write()
                # The request's own projection keeps what it read.
                self.assertEqual(read_once("example.memo", _readings), 0)

            derive_ahead()
            with projection_scope():
                self.assertEqual(read(), 1)

    def test_only_the_ways_last_asked_are_kept(self):
        with declared("test.ahead.kept", reads=(READING,), ahead=2) as (register, calls):
            read = register(lambda window: (window, _readings()))
            for window in ("january", "february", "march"):
                with projection_scope():
                    read(window)
            _write()

            derive_ahead()

        self.assertEqual(list(calls[3:]), [("february",), ("march",)])

    def test_a_question_nobody_asked_lately_is_forgotten(self):
        with declared("test.ahead.old", reads=(READING,)) as (register, _calls):
            read = register(_readings)
            with projection_scope():
                read()
            _write()
            later = time.monotonic() + derivations.ASKED_WITHIN + 1

            with mock.patch.object(derivations.monotonic_time, "monotonic", return_value=later):
                self.assertEqual(derive_ahead(), [])

        self.assertEqual(derivations._ASKS["test.ahead.old"], {})

    def test_one_that_fails_is_forgotten_and_the_rest_are_asked(self):
        state = {"fail": False}

        def failing():
            if state["fail"]:
                raise RuntimeError("no")
            return _readings()

        with (
            declared("test.ahead.fails", reads=(READING,)) as (register_failing, _),
            declared("test.ahead.works", reads=(READING,)) as (register, _calls),
        ):
            fails, works = register_failing(failing), register(_readings)
            with projection_scope():
                fails()
                works()
            _write()
            state["fail"] = True

            with self.assertLogs("severino.derivations", level="ERROR"):
                asked = derive_ahead()

            self.assertEqual(asked, ["test.ahead.works"])
            self.assertEqual(derivations._ASKS["test.ahead.fails"], {})

    def test_what_a_moment_alone_moves_is_asked_again_with_all_it_keys_and_a_write_asks_only_its_readers(self):
        ends = MOMENT + timedelta(minutes=5)
        with (
            frozen(MOMENT) as clock,
            declared("test.ahead.ended", reads=(READING,), compared=True) as (ended_as, _),
            declared("test.ahead.apart", reads=("projects.Project",)) as (apart_as, _),
        ):
            ended = ended_as(lambda: answer_clock.reached(ends))
            apart = apart_as(lambda: 0)
            with declared("test.ahead.keyed", reads=(ended,)) as (keyed_as, _):
                keyed = keyed_as(ended)
                with projection_scope():
                    self.assertEqual((keyed(), apart()), (False, 0))
                with mock.patch.object(derivations, "_ask_once", wraps=derivations._ask_once) as looked:
                    derive_ahead(written={UpstreamReading._meta.db_table})
                self.assertNotIn("test.ahead.apart", [call.args[0] for call in looked.call_args_list])

                clock.shift(timedelta(minutes=6))
                self.assertIn("test.ahead.keyed", derive_ahead(written=set()))

    def _keyed_on_a_part(self, part, asks: int):
        """A question asked ``asks`` ways, whose answer ``part`` alone keys."""

        part_as, _ = self.enterContext(declared(f"test.ahead.part{asks}", reads=(READING,), compared=True))
        whole_as, _ = self.enterContext(declared(f"test.ahead.whole{asks}", reads=(part_as(part),), ahead=asks))
        whole = whole_as(lambda way: way)
        for way in range(asks):
            with projection_scope():
                whole(way)

    def test_a_pass_that_finds_nothing_new_reads_no_more_however_many_questions_it_looks_at(self):
        sent = []
        for asks in (2, 12):
            derivations.forget()
            self._keyed_on_a_part(lambda: 0, asks)
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(derive_ahead(written={UpstreamReading._meta.db_table}), [])
            sent.append(len(captured))

        self.assertEqual(sent[0], sent[1])

    def test_an_answer_whose_moment_comes_during_a_pass_moves_the_questions_it_keys_that_are_still_to_ask(self):
        ends = MOMENT + timedelta(minutes=5)
        with frozen(MOMENT) as clock:
            self._keyed_on_a_part(lambda: answer_clock.reached(ends), 3)
            # The moment comes once the part and the first way were looked at.
            waits = iter((0, 0, 6))
            asked = derive_ahead(lambda: clock.shift(timedelta(minutes=next(waits, 0))))

        self.assertEqual(asked, ["test.ahead.whole3"] * 2)

    def test_an_answer_that_cannot_be_kept_is_not_derived_in_a_loop(self):
        with declared("test.ahead.unkept", reads=(READING,)) as (register, calls):
            read = register(lambda: (*(lambda: None, _readings())[1:], lambda: None))
            with projection_scope(), self.assertLogs("severino.derivations", level="ERROR"):
                read()
            _write()

            with self.assertLogs("severino.derivations", level="ERROR"):
                derive_ahead()
            self.assertEqual(derive_ahead(), [])

        self.assertEqual(len(calls), 2)

    def test_it_wakes_next_when_the_earliest_answer_stops_standing(self):
        soon, later = MOMENT + timedelta(minutes=5), MOMENT + timedelta(hours=2)

        with (
            frozen(MOMENT),
            declared("test.ahead.soon", reads=(READING,)) as (register_soon, _),
            declared("test.ahead.later", reads=(READING,)) as (register_later, _calls),
        ):
            first = register_soon(lambda: answer_clock.reached(soon))
            second = register_later(lambda: answer_clock.reached(later))
            self.assertIsNone(derivations.next_due())
            with projection_scope():
                first()
                second()

            self.assertEqual(derivations.next_due(), soon)

    def test_using_hq_is_what_a_question_asked_ahead_is_on_behalf_of(self):
        seen = []

        def use():
            seen.append((derivations.asked_ahead(), recently_used()))
            return _readings()

        # Nobody has used HQ: its activity was never noted.
        with declared("test.ahead.use", reads=(READING,)) as (register, _calls):
            read = register(use)
            with projection_scope():
                read()
            _write()
            derive_ahead()

        self.assertEqual(seen, [(False, False), (True, True)])


def _until_of(name: str) -> datetime | None:
    """When the answer this projection was given for ``name`` stops standing."""

    answered = read_once("derivation.answered", dict)
    return next(until for key, until in answered.items() if key.slot.startswith(f"{name}:"))


class AskedTwiceTests(Remembering, TestCase):
    """What one derivation is told by another holds whether or not the other
    was already answered in this projection."""

    def test_an_answer_already_given_still_bounds_the_one_that_asks_next(self):
        with (
            frozen(MOMENT),
            declared("test.twice.part", reads=(READING,), learns=True) as (register_part, _),
            declared("test.twice.whole", reads=(READING,)) as (register, _calls),
        ):
            part = register_part(lambda: (answer_clock.reached(MOMENT + timedelta(minutes=1)), _readings())[1])
            whole = register(lambda: part() + 1)
            with projection_scope():
                part()
                whole()
                until = _until_of("test.twice.whole")

        self.assertEqual(until, MOMENT + timedelta(minutes=1))

    def test_an_answer_already_given_still_says_what_it_reads(self):
        # The part learns its tables, or declares them.
        for n, part_reads in enumerate(({"reads": (), "learns": True}, {"reads": (READING,)})):
            with (
                self.subTest(**part_reads),
                declared(f"test.twice.reads{n}", **part_reads) as (register_part, _),
                declared(f"test.twice.asks{n}", reads=(), learns=True) as (register, calls),
            ):
                part = register_part(_readings)
                whole = register(lambda part=part: part() + 1)
                with projection_scope():
                    part()
                    self.assertEqual(whole(), 1 + n)
                _write(f"key{n}")

                with projection_scope():
                    self.assertEqual(whole(), 2 + n)
                self.assertEqual(len(calls), 2)

    def test_what_the_request_already_read_is_read_again_where_it_is_seen(self):
        """A learning computation learns its tables from the statements it runs,
        so a read the request made before it does not hide one."""

        with declared("test.twice.memo", reads=(), learns=True) as (register, calls):
            read = register(lambda: read_once("example.shared", _readings))
            with projection_scope():
                read_once("example.shared", _readings)
                self.assertEqual(read(), 0)
            _write()

            with projection_scope():
                self.assertEqual(read(), 1)

        self.assertEqual(len(calls), 2)


def signaling(function: Callable[[], Any], *, calls: int = 1) -> tuple[Callable[[], Any], threading.Event]:
    """``function``, answering as it does, and an event set once it has been
    called ``calls`` times on any thread, which a test waits on for a call
    another thread makes (a keeper's)."""

    called, counted = threading.Event(), itertools.count(1)

    def signaled() -> Any:
        try:
            return function()
        finally:
            if next(counted) >= calls:
                called.set()

    return signaled, called


@contextmanager
def past_its_first_pass(*duties: Duty) -> Iterator[None]:
    """The keeper running, its first pass ended, which its first visits follow."""

    ended = threading.Event()
    with (
        mock.patch.object(ahead.page_costs, "visit_listed", lambda _between: ended.set()),
        ahead.keeping(duties, visits=True),
    ):
        if not ended.wait(30):
            raise AssertionError("The first pass never ended.")
        yield


class KeeperThreadTests(Remembering, TransactionTestCase):
    """The thread the web application runs: woken by a commit, stopped with it."""

    def test_a_commit_by_another_process_wakes_the_thread_and_the_answer_is_stored_off_the_request(self):
        from hq.platform.core.tests.test_wal_watch import committed_elsewhere

        # The keeper's pass is the second call, after the request's.
        readings, recomputed = signaling(_readings, calls=2)
        with declared("test.keeper.thread", reads=(READING,)) as (register, calls):
            read = register(readings)
            with projection_scope():
                read()
            with ahead.keeping():
                committed_elsewhere(
                    connection.settings_dict["NAME"],
                    "INSERT INTO core_upstreamreading (key, value, observed_at)"
                    f" VALUES ('one', '{{}}', '{MOMENT.isoformat()}')",
                )
                self.assertTrue(recomputed.wait(10))
                thread = ahead.KEEPER._thread

            self.assertEqual(len(calls), 2)
            self.assertIsNone(ahead.KEEPER._thread)
            self.assertFalse(thread.is_alive())
            with projection_scope(), counting() as (ran, _served):
                self.assertEqual(read(), 1)
            self.assertEqual(dict(ran), {})

    def test_neither_a_duty_nor_the_first_visits_hold_the_start_and_both_end_with_the_thread(self):
        started, steps = threading.Event(), []
        duty = Duty((), lambda: steps.append(started.wait(10)))

        def walk(between):
            # The start has returned while this runs.
            steps.append(started.wait(10))
            while between():
                steps.append(True)

        with (
            mock.patch.object(ahead, "STOPS_WITHIN", 60.0),
            mock.patch.object(ahead.page_costs, "visit_listed", walk),
            ahead.keeping((duty,), visits=True),
        ):
            started.set()
            thread = ahead.KEEPER._thread

        self.assertFalse(thread.is_alive())
        self.assertGreater(len(steps), 1)
        self.assertTrue(all(steps))

    def test_the_pages_are_told_what_a_duty_wrote_though_nothing_else_commits(self):
        from hq.platform.core import live

        told = threading.Event()

        def heard(tables: frozenset[str]) -> None:
            if UpstreamReading._meta.db_table in tables:
                told.set()

        with mock.patch.object(live.HUB, "told", heard), ahead.keeping((Duty((), _write),)):
            self.assertTrue(told.wait(10))

    def test_a_duty_never_waits_for_the_thread_to_derive(self):
        # What makes the duty due: an ask from inside the pass's first
        # question while a request derives (a press landing mid-pass, its
        # page drawing), or the write that starts the pass.
        for case, asked in (("asked mid-pass", True), ("its table written", False)):
            with self.subTest(case):
                self.assertTrue(self._settled_while_deriving(asked=asked), "The duty waited for the pass to derive.")

    def _settled_while_deriving(self, *, asked: bool) -> bool:
        """Whether a duty made due as the keeper's pass begins is settled
        before the pass's second question."""

        from hq.platform.application import derived_flight as flight

        derivations.forget()
        armed, registered, settled, answered = (threading.Event() for _ in range(4))
        reads = () if asked else (UpstreamReading._meta.label,)
        duty = Duty(reads, lambda: settled.set() if armed.is_set() else None)
        seen: list[bool] = []

        def request() -> None:
            with flight.for_a_request(ahead=False):
                registered.set()
                # Still deriving until the pass has asked both questions.
                answered.wait(30)

        def question() -> int:
            if armed.is_set():
                if asked and not seen:
                    threading.Thread(target=request).start()
                    registered.wait(10)
                    duty.ask()
                    seen.append(True)
                else:
                    seen.append(settled.is_set())
                if len(seen) == 2:
                    answered.set()
            return _readings()

        with (
            declared("test.keeper.first", reads=(READING,)) as (first, _),
            declared("test.keeper.second", reads=(READING,)) as (second, _),
            # Longer than the wait below: a pass that gave way in full never
            # reaches its second question in time.
            mock.patch.object(flight, "GIVES_WAY", 60.0),
        ):
            questions = (first(question), second(question))
            with projection_scope():
                for ask in questions:
                    ask()
            with past_its_first_pass(duty):
                armed.set()
                _write("asked" if asked else "written")
                self.assertTrue(answered.wait(30), "The pass never asked both questions.")
        return seen[-1]


class OneThreadDerivesTests(Remembering, TransactionTestCase):
    """An answer two threads want at once is derived by one of them."""

    def _ask_from_another_thread(self, read, found):
        def ask():
            try:
                with projection_scope():
                    found.append(read())
            finally:
                connection.close()

        thread = threading.Thread(target=ask)
        thread.start()
        return thread

    def test_the_second_waits_for_the_first_and_is_served_its_answer(self):
        from hq.platform.application import derived_flight as flight

        started, release, waiting = threading.Event(), threading.Event(), threading.Event()
        awaited = flight.awaited

        def slow():
            started.set()
            release.wait(10)
            return _readings()

        def awaiting(key, name):
            if key in flight._IN_FLIGHT:
                waiting.set()
            return awaited(key, name)

        with (
            declared("test.flight.slow", reads=(READING,)) as (register, calls),
            mock.patch.object(flight, "awaited", awaiting),
        ):
            read = register(slow)
            found: list[int] = []
            first = self._ask_from_another_thread(read, found)
            self.assertTrue(started.wait(10))
            second = self._ask_from_another_thread(read, found)
            # The second is waiting on the first, not deriving beside it.
            self.assertTrue(waiting.wait(10))
            self.assertEqual(len(calls), 1)
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(found, [0, 0])
        self.assertEqual(len(calls), 1)

    def test_a_pass_handed_a_requests_answer_still_remembers_the_question(self):
        from hq.platform.application import derived_flight as flight

        here = threading.current_thread()
        started, release = threading.Event(), threading.Event()
        awaited = flight.awaited

        def slow():
            if threading.current_thread() is not here:
                started.set()
                release.wait(10)
            return _readings()

        def awaiting(key, name):
            # The pass waits on the request's answer: let the request finish.
            release.set()
            return awaited(key, name)

        with declared("test.flight.handed", reads=(READING,)) as (register, calls):
            read = register(slow)
            with projection_scope():
                read()
            _write()
            found: list[int] = []
            asking = self._ask_from_another_thread(read, found)
            self.assertTrue(started.wait(10))
            with (
                mock.patch.object(flight, "GIVES_WAY", 0.01),
                mock.patch.object(flight, "awaited", awaiting),
                self.assertNoLogs("severino.derivations", "ERROR"),
            ):
                derive_ahead()
            asking.join(10)

            self.assertEqual(found, [1])
            self.assertEqual([name for name, _variant, _ask in derivations._remembered()], ["test.flight.handed"])
        # Once before the write, once by the request; the pass was handed its answer.
        self.assertEqual(len(calls), 2)

    def test_a_thread_inside_a_transaction_derives_for_itself(self):
        started, release = threading.Event(), threading.Event()
        here = threading.current_thread()

        def slow():
            if threading.current_thread() is not here:
                started.set()
                release.wait(10)
            return _readings()

        with declared("test.flight.atomic", reads=(READING,)) as (register, calls):
            read = register(slow)
            found: list[int] = []
            first = self._ask_from_another_thread(read, found)
            self.assertTrue(started.wait(10))
            # It may hold the write lock the other needs to store its answer,
            # so it does not wait on it.
            with transaction.atomic(), projection_scope():
                self.assertEqual(read(), 0)
            self.assertEqual(len(calls), 2)
            release.set()
            first.join(10)

    def test_a_derivation_that_fails_releases_whoever_waits(self):
        from hq.platform.application import derived_flight as flight

        started, release = threading.Event(), threading.Event()
        state = {"fail": True}

        def failing():
            if state["fail"]:
                started.set()
                release.wait(10)
                raise RuntimeError("no")
            return _readings()

        with declared("test.flight.fails", reads=(READING,)) as (register, _calls):
            read = register(failing)
            found: list[int] = []

            def first_ask():
                try:
                    with projection_scope():
                        read()
                except RuntimeError:
                    # The failure is the point: what the second thread does next is asserted.
                    pass
                finally:
                    connection.close()

            first = threading.Thread(target=first_ask)
            first.start()
            self.assertTrue(started.wait(10))
            state["fail"] = False
            second = self._ask_from_another_thread(read, found)
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(found, [0])
        self.assertEqual(flight._IN_FLIGHT, {})

    def test_a_pass_waits_between_questions_while_a_request_derives(self):
        from hq.platform.application import derived_flight as flight

        started, release = threading.Event(), threading.Event()
        here = threading.current_thread()

        def slow():
            if threading.current_thread() is not here:
                started.set()
                release.wait(10)
            return _readings()

        with (
            declared("test.flight.turn.request", reads=(READING,), ahead=0) as (register_slow, _),
            declared("test.flight.turn.asked", reads=(READING,)) as (register, calls),
        ):
            request, asked = register_slow(slow), register(_readings)
            with projection_scope():
                asked()
            _write()
            found: list[int] = []
            asking = self._ask_from_another_thread(request, found)
            self.assertTrue(started.wait(10))
            self.assertTrue(flight._REQUESTS)

            waited = []
            give_way = flight.give_way

            def giving_way():
                waited.append(give_way())
                return waited[-1]

            with (
                mock.patch.object(flight, "GIVES_WAY", 0.2),
                mock.patch.object(flight, "give_way", giving_way),
            ):
                derive_ahead()
            release.set()
            asking.join(10)

        # The pass waited its turn behind the request still deriving, and was not let in.
        self.assertIn(False, waited)
        self.assertEqual(len(calls), 2)
        self.assertFalse(flight._REQUESTS)

    def test_a_pass_gives_way_to_a_request_until_its_answer_is_made(self):
        # The request derives nothing, as one served an answer while it refreshes, and its body never ends.
        from hq.platform.application import derived_flight as flight

        def streamed(_request):
            left.append(flight.give_way())
            return StreamingHttpResponse(itertools.repeat(b""))

        def failed(_request):
            left.append(flight.give_way())
            raise ZeroDivisionError

        for answer, ends in ((streamed, contextlib.nullcontext()), (failed, self.assertRaises(ZeroDivisionError))):
            left: list[bool] = []
            with self.subTest(answer.__name__), mock.patch.object(flight, "GIVES_WAY", 0.0):
                with ends:
                    RequestContextMiddleware(answer)(RequestFactory().get("/"))
                self.assertEqual([*left, flight.give_way()], [False, True])

    def test_a_visit_no_reader_made_waits_for_a_request_unless_it_derives_what_one_may_wait_for(self):
        from hq.platform.application import derived_flight as flight

        def sent_beside(holding: contextlib.AbstractContextManager[Any]) -> bool:
            """Whether a visit sent its statement before a request in flight ended."""

            waits, sent = threading.Event(), threading.Event()

            def give_way() -> bool:
                waits.set()
                return ended.wait(10)

            def visit() -> None:
                try:
                    with flight.behind_requests(), holding:
                        _readings()
                        sent.set()
                        waits.set()
                finally:
                    connection.close()

            ended, visiting = threading.Event(), threading.Thread(target=visit)
            with mock.patch.object(flight, "give_way", give_way):
                visiting.start()
                self.assertTrue(waits.wait(10))
                beside = sent.is_set()
                ended.set()
                visiting.join(10)
            self.assertTrue(sent.is_set(), "The visit never went on.")
            return beside

        self.assertFalse(sent_beside(contextlib.nullcontext()))
        self.assertTrue(sent_beside(flight.deriving("test.flight.visit")))


class ServedWhileRefreshedTests(Remembering, TransactionTestCase):
    """A request that comes while the keeper's pass has a change in hand."""

    def _asked_by(self, reader: tuple[str, str], read: Callable[[], Any]) -> tuple[Any, dict[str, int]]:
        """What ``reader`` is answered from another thread, as a request reads
        it, and what that request derived for itself."""

        from hq.platform.application.request import context as request_context
        from hq.platform.core.bindings import operation_context

        found: list[tuple[Any, dict[str, int]]] = []

        def ask():
            try:
                with (
                    request_context.bind(object()),
                    operation_context(interface=reader[0], actor=reader[1], operation="test.read"),
                    projection_scope(),
                    counting() as (ran, _served),
                ):
                    value = read()
                found.append((value, dict(ran)))
            finally:
                connection.close()

        thread = threading.Thread(target=ask)
        thread.start()
        thread.join(30)
        return found[0]

    def _wrote_as(self, reader: tuple[str, str], operation: str = "test.write") -> None:
        """A change ``reader`` makes through a door: its row and its own audit row."""

        from hq.platform.application.request import context as request_context
        from hq.platform.core.audit import record_event
        from hq.platform.core.bindings import operation_context

        with (
            request_context.bind(object()),
            operation_context(interface=reader[0], actor=reader[1], operation=operation),
            transaction.atomic(),
        ):
            _write()
            record_event(action="create", message="A reading.")

    def _while_the_pass_is_busy(self, write: Callable[[], None], *readers: tuple[str, str]) -> list[tuple[int, dict]]:
        """What each reader is answered while the keeper's pass, woken by
        ``write``, is busy on another question that reads the same table."""

        started, release = threading.Event(), threading.Event()

        def slow():
            if derivations.asked_ahead():
                started.set()
                release.wait(30)
            return _readings()

        with (
            declared(f"test.refresh.{self._testMethodName}.slow", reads=(READING,)) as (register_slow, _),
            declared(f"test.refresh.{self._testMethodName}.page", reads=(READING,)) as (register, _calls),
        ):
            first, page = register_slow(slow), register(_readings)
            with projection_scope():
                first()
                page()
            answered = []
            with past_its_first_pass():
                try:
                    write()
                    self.assertTrue(started.wait(30), "The pass never began.")
                    answered = [self._asked_by(reader, page) for reader in readers]
                finally:
                    release.set()
            # Once the pass has ended, everyone reads what it stored.
            answered += [self._asked_by(reader, page) for reader in readers]
        return answered

    def test_a_request_never_waits_on_the_pass_deriving_its_own_answer(self):
        from hq.platform.application import derived_flight as flight

        started, release = threading.Event(), threading.Event()

        def slow():
            if derivations.asked_ahead():
                started.set()
                release.wait(60)
            return _readings()

        # Long enough that a request waiting on the pass is never answered in time.
        with mock.patch.object(flight, "WAITS", 60.0), declared("test.refresh.own", reads=(READING,)) as (register, _):
            page = register(slow)
            with projection_scope():
                page()
            with past_its_first_pass():
                try:
                    _write()
                    self.assertTrue(started.wait(30), "The pass never began.")
                    answered = self._asked_by(("web", "reader"), page)
                finally:
                    release.set()

        self.assertEqual(answered, (0, {}))

    def test_an_answer_built_from_one_served_while_refreshed_is_never_kept_as_current(self):
        # The shape of a page that asks a question and then one built on it:
        # the findings and Notifications built on them, the readable notifications and
        # its count.
        started, release = threading.Event(), threading.Event()
        reader = ("web", "reader")

        def slow():
            if derivations.asked_ahead():
                started.set()
                release.wait(30)
            return _readings()

        with (
            declared("test.refresh.built.slow", reads=(READING,)) as (register_slow, _),
            declared("test.refresh.built.inner", reads=(READING,)) as (register_inner, _),
            declared("test.refresh.built.outer", reads=(READING,)) as (register_outer, _),
        ):
            first, inner = register_slow(slow), register_inner(_readings)
            outer = register_outer(inner)
            with projection_scope():
                first()
                inner()
            with past_its_first_pass():
                try:
                    _write()
                    self.assertTrue(started.wait(30), "The pass never began.")
                    during, _ran = self._asked_by(reader, lambda: (inner(), outer()))
                finally:
                    release.set()
            # The pass derived what the request was served unstored.
            after = self._asked_by(reader, outer)

        self.assertEqual(during, (0, 0))
        self.assertEqual(after, (1, {}))

    def test_a_reader_whose_own_write_outdated_the_answer_is_never_served_it(self):
        writer, other = ("web", "writer"), ("web", "other")

        # The other reader asks first: the writer's ask then stores what it derived.
        answered = self._while_the_pass_is_busy(lambda: self._wrote_as(writer), other, writer)

        self.assertEqual(answered, [(0, {}), (1, {f"test.refresh.{self._testMethodName}.page": 1}), (1, {}), (1, {})])

    def test_a_page_that_asks_for_its_readings_as_it_opens_is_no_write_of_its_readers(self):
        reader = ("web", "reader")

        answered = self._while_the_pass_is_busy(lambda: self._wrote_as(reader, "visit.refresh"), reader)

        self.assertEqual(answered, [(0, {}), (1, {})])

    def test_an_answer_is_never_served_across_a_change_to_who_may_read_what(self):
        from django.contrib.auth import get_user_model

        def revoked():
            with transaction.atomic():
                _write()
                get_user_model().objects.create(username="revoked")

        answered = self._while_the_pass_is_busy(revoked, ("web", "reader"))

        self.assertEqual(answered, [(1, {f"test.refresh.{self._testMethodName}.page": 1}), (1, {})])

    def test_a_stamp_of_when_somebody_was_last_seen_keeps_no_reader_from_the_stored_answers(self):
        person, device = operator(username="seen"), Device(node_id="n1", name="laptop")
        agent = Principal("agent", MCP_INTERFACE, frozenset(), granted=frozenset({"read"}))
        observe(agent, device)
        AgentIdentity.objects.update(last_seen=timezone.now() - TOUCH_INTERVAL)
        AgentDevice.objects.update(last_seen=timezone.now() - TOUCH_INTERVAL)

        def seen():
            with transaction.atomic():
                _write()
                assign(person, person.person_role.role)
                update_last_login(None, person)
                observe(agent, device)
                SessionStore().save()

        answered = self._while_the_pass_is_busy(seen, ("web", "reader"))

        self.assertEqual(answered, [(0, {}), (1, {})])

    def test_a_keeper_that_stopped_moving_holds_no_page_to_an_old_answer(self):
        from hq.platform.application import derived_flight as flight

        # No time at all to move on: the pass is past it as soon as it began.
        with (
            mock.patch.object(ahead, "SETTLES_LONGEST", 0.0),
            mock.patch.object(flight, "GIVES_WAY", 0.0),
            mock.patch.object(flight, "WAITS", 0.0),
        ):
            answered = self._while_the_pass_is_busy(_write, ("web", "reader"))

        self.assertEqual(answered, [(1, {f"test.refresh.{self._testMethodName}.page": 1}), (1, {})])
