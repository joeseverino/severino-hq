"""Derived facts: computed once per change of their inputs, and never served stale."""

import pickle
import sys
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from unittest import mock

from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, connections, transaction
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.content.models import ContentItem
from hq.domains.control_plane.models import ApprovalRequest, ManagedResource
from hq.platform.application import answer_clock, derivations, derived_store, expiry, moments, plugins
from hq.platform.application.code_identity import code_identity
from hq.platform.application.conditions import stamped
from hq.platform.application.derivation_testing import frozen, uncached
from hq.platform.application.derivations import DERIVATIONS, counting, derivation
from hq.platform.application.expiry import days_until
from hq.platform.application.history import asked_by
from hq.platform.application.projection import projected, projection_scope
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.application.tests.host_only import host_only
from hq.platform.application.tests.test_code_identity import FIRST, PACKAGE, SECOND, importable
from hq.platform.core import derived_cache, revisions
from hq.platform.core.bench import seed
from hq.platform.core.demo_mode import demo_scope
from hq.platform.core.derived_cache import CACHE_ALIAS
from hq.platform.core.example_estate.names import HQ
from hq.platform.core.models import ActionItemRead, Revision, UpstreamReading
from hq.platform.core.testing import declare, operator

READING = UpstreamReading._meta.db_table
# A window the seeded estate has events in.
WINDOW = (date(2026, 1, 1), date(2027, 12, 31))
MOMENT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _revision(table: str) -> int:
    found = revisions.read()
    assert found is not None
    return found.of([table])[0]


@contextmanager
def declared(name: str, **options):
    """A derivation that exists for one test."""

    calls: list[tuple] = []

    def register(function):
        def compute(*args):
            calls.append(args)
            return function(*args)

        return derivation(name, **options)(compute)

    try:
        yield register, calls
    finally:
        DERIVATIONS.pop(name, None)


def _readings() -> int:
    return UpstreamReading.objects.count()


def _running(code: str):
    """The derived cache as the process running ``code`` keys it."""

    derived = {**settings.CACHES[CACHE_ALIAS], "KEY_PREFIX": code}
    return override_settings(CACHES={**settings.CACHES, CACHE_ALIAS: derived})


class RevisionTests(TestCase):
    def test_every_model_table_carries_the_three_triggers(self):
        tables = revisions.counted_tables()
        with connection.cursor() as cursor:
            cursor.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
            present = {name for (name,) in cursor.fetchall()}

        self.assertIn(READING, tables)
        self.assertIn(ContentItem.related_documentation.through._meta.db_table, tables)
        self.assertNotIn(Revision._meta.db_table, tables)
        missing = [
            f"{table}:{event}"
            for table in tables
            for event in revisions.EVENTS
            if f"{revisions.TRIGGER_PREFIX}{table}_{event}" not in present
        ]
        self.assertEqual(missing, [])

    def test_a_table_without_its_triggers_has_no_revision_and_a_new_one_once_it_has(self):
        before = revisions.read().of([READING])
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TRIGGER "{revisions.TRIGGER_PREFIX}{READING}_update"')

        with self.assertLogs("severino.revisions", "ERROR"):
            self.assertIsNone(revisions.read().of([READING]))

        # What was written meanwhile moved nothing.
        for _ in range(2):
            revisions.install()
            self.assertEqual(revisions.read().of([READING]), (before[0] + 1,))

    def test_install_forgets_a_table_no_model_owns(self):
        """A deleted model leaves its trigger and its revision behind; once
        both are gone, the key that moves with every table stands again."""

        with connection.cursor() as cursor:
            cursor.execute(
                f'CREATE TRIGGER "{revisions.TRIGGER_PREFIX}gone_insert" AFTER INSERT ON '
                f'"{READING}" BEGIN SELECT 1; END'
            )
        Revision.objects.create(name="gone", value=3)

        revisions.install()

        self.assertNotIn(f"{revisions.TRIGGER_PREFIX}gone_insert", revisions.read().triggers)
        with projection_scope():
            self.assertIsNotNone(derivations.every_revision())


class AutocommitRevisionTests(TransactionTestCase):
    def test_a_rolled_back_write_takes_its_revision_and_its_stored_value_with_it(self):
        with declared("test.rollback", reads=("core.UpstreamReading",)) as (register, calls):
            count = register(_readings)
            self.assertEqual(count(), 0)
            before = _revision(READING)

            def write_then_fail():
                with transaction.atomic():
                    UpstreamReading.objects.create(key="gone", value={}, observed_at=MOMENT)
                    self.assertEqual(count(), 1)
                    raise RuntimeError

            with self.assertRaises(RuntimeError):
                write_then_fail()

            self.assertEqual(_revision(READING), before)
            self.assertEqual(count(), 0)
            self.assertEqual(len(calls), 2)


class SerializedDerivationTests(TransactionTestCase):
    def test_a_capability_deriving_before_it_writes_holds_no_writer_back(self):
        """Work ``serialized`` runs takes the write lock at its own first
        write, however much it derives before it, and what it derived is
        stored once it commits."""

        from hq.platform.core.database import holds_write_lock, serialized

        with declared("test.serialized", reads=("core.UpstreamReading",)) as (register, calls):
            count = register(_readings)

            def work():
                count()
                return holds_write_lock()

            self.assertFalse(serialized(work))
            with projection_scope():
                count()
            self.assertEqual(len(calls), 1)


class ConcurrentDerivationTests(TransactionTestCase):
    def test_an_answer_a_taken_write_lock_kept_unstored_answers_every_thread_and_the_next_store_writes_it(self):
        import threading

        def ask():
            try:
                with derived_store.together():
                    found.append(count())
            finally:
                connections.close_all()

        def in_another_thread():
            thread = threading.Thread(target=ask)
            thread.start()
            thread.join(30)

        found: list[int] = []
        with (
            declared("test.held", reads=("core.UpstreamReading",)) as (register, calls),
            declared("test.next", reads=("core.UpstreamReading",)) as (register_next, _),
        ):
            count, following = register(_readings), register_next(_readings)
            with transaction.atomic():
                # This thread holds the lock: neither request waits for it.
                in_another_thread()
                in_another_thread()
                self.assertIsNone(derived_store.store().get(self._slot("test.held")))
            self.assertEqual((found, len(calls)), ([0, 0], 1))

            following()

            self.assertIsNotNone(derived_store.store().get(self._slot("test.held")))

    def _slot(self, name: str) -> str:
        return derivations._slot(DERIVATIONS[name], DERIVATIONS[name].variant((), {}))


class DerivationTests(TestCase):
    def test_it_runs_once_per_change_of_what_it_reads(self):
        with declared("test.count", reads=("core.UpstreamReading",)) as (register, calls):
            count = register(_readings)

            self.assertEqual((count(), count(), len(calls)), (0, 0, 1))
            Asset.objects.create(item_name="Example")
            self.assertEqual((count(), len(calls)), (0, 1))
            UpstreamReading.objects.create(key="one", value={}, observed_at=MOMENT)
            self.assertEqual((count(), count(), len(calls)), (1, 1, 2))

    def test_a_value_stored_by_other_code_is_never_served_to_this_code(self):
        with (
            declared("test.code", reads=("core.UpstreamReading",)) as (register, calls),
            importable({"nodes.py": FIRST}) as root,
        ):
            count = register(_readings)
            before = code_identity([PACKAGE])
            (root / "nodes.py").write_text(SECOND)
            after = code_identity([PACKAGE])

            with _running(before):
                count()
            with _running(after):
                count()
                self.assertEqual(len(calls), 2)
            with _running(before):
                count()
            # Each identity keeps an entry of its own.
            self.assertEqual(len(calls), 2)

    def test_a_stored_answer_stands_however_many_others_are_stored(self):
        # Every other entry is stored after it, and keyed after it: this
        # code's other answers, and a previous release's still in the table.
        with declared("test.kept", reads=("core.UpstreamReading",)) as (register, calls):
            count = register(_readings)
            count()
            others = {f"test.later:{n}": n for n in range(300)}
            caches[CACHE_ALIAS].keep(others)
            with _running("f" * 16):
                caches[CACHE_ALIAS].keep(others)

            self.assertEqual((count(), len(calls)), (0, 1))

    def test_an_expired_answer_is_a_miss_and_its_read_writes_nothing(self):
        # A demo refuses every write, so a read that deletes what it finds is an error there.
        with (
            declared("test.expired", reads=("core.UpstreamReading",)) as (register, calls),
            frozen(MOMENT) as clock,
            demo_scope(True),
        ):
            count = register(_readings)
            count()
            clock.shift(timedelta(days=2))

            with self.assertNoLogs("severino.derivations", "ERROR"):
                self.assertEqual((count(), len(calls)), (0, 2))

    def test_a_page_derives_its_own_question_once_after_another_derivation_asked_it(self):
        # After a change, the page reads both answers ahead and misses; the outer
        # one, learning in a projection of its own, stores the inner meanwhile.
        reads = ("core.UpstreamReading",)
        with (
            declared("test.inner", reads=reads) as (inner_of, calls),
            declared("test.outer", reads=reads, learns=True) as (outer_of, _),
        ):
            inner = inner_of(_readings)
            outer = outer_of(lambda: inner() + 1)

            def visit():
                with projection_scope(derivations.page_seed("/example/#")):
                    return outer(), inner()

            self.assertEqual(visit(), (1, 0))
            UpstreamReading.objects.create(key="one", value={}, observed_at=MOMENT)
            self.assertEqual((visit(), len(calls)), ((2, 1), 2))

    def test_a_page_reads_its_stored_answers_at_once_after_one_derived_a_keyed_answer(self):
        # A learning derivation, as an extension's provider is, asks one keyed
        # on a compared answer while the page is first asked.
        reads = ("core.UpstreamReading",)
        with (
            declared("test.key", reads=reads, compared=True) as (key_of, _),
            declared("test.other", reads=reads) as (other_of, _),
        ):
            held = key_of(lambda: UpstreamReading.objects.exists())  # noqa: PLW0108 - a function of its own, so it registers apart from the manager
            other = other_of(_readings)
            with (
                declared("test.keyed", reads=(held,)) as (keyed_of, _),
                declared("test.learner", reads=(), learns=True) as (learner_of, _),
            ):
                keyed = keyed_of(lambda: (held(),))
                learner = learner_of(keyed)

                def visit():
                    with (
                        projection_scope(derivations.page_seed("/example/#")),
                        CaptureQueriesContext(connection) as queries,
                    ):
                        learner(), other()
                    return [query for query in queries if '"hq_derived"' in query["sql"]]

                visit()
                self.assertEqual(len(visit()), 1, "the page's stored answers are read in one statement")

    def test_a_call_outside_any_projection_costs_what_a_projections_first_does(self):
        # Outside a projection nothing is read once, so each read of the
        # revisions is a query of its own: a stored answer is served on one.
        with declared("test.unscoped", reads=("core.UpstreamReading",)) as (register, _calls):
            count = register(_readings)
            count()

            with projection_scope(), CaptureQueriesContext(connection) as scoped:
                count()
            with CaptureQueriesContext(connection) as unscoped:
                count()
            self.assertEqual(len(unscoped), len(scoped))

    def test_arguments_are_answered_apart(self):
        with declared("test.vary", reads=("core.UpstreamReading",), vary=lambda prefix: prefix.lower()) as (
            register,
            calls,
        ):
            keys = register(lambda prefix: prefix)

            self.assertEqual((keys("a"), keys("b"), keys("A")), ("a", "b", "a"))
            self.assertEqual(len(calls), 2)

    def test_a_derivation_holds_no_longer_than_one_it_calls(self):
        deadline = MOMENT + timedelta(minutes=5)
        with (
            declared("test.inner", reads=("core.UpstreamReading",)) as (inner, _),
            declared("test.outer", reads=("core.UpstreamReading",)) as (outer, calls),
            frozen(MOMENT),
        ):
            due = inner(lambda: answer_clock.reached(deadline))
            both = outer(lambda: (due(),))

            self.assertEqual((both(), len(calls)), ((False,), 1))
            # Answered from the cache, the inner one still passes its deadline on.
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM hq_derived WHERE cache_key LIKE %s", ["%test.outer%"])
            self.assertEqual((both(), len(calls)), ((False,), 2))
            with frozen(deadline):
                self.assertEqual((both(), len(calls)), ((True,), 3))

    def test_a_derivation_holds_no_longer_than_a_read_it_shares_however_that_was_first_made(self):
        from ..labels import say

        deadline = MOMENT + timedelta(minutes=5)
        with (
            declared("test.asked", reads=("core.UpstreamReading",)) as (inner, _),
            declared("test.shares", reads=("core.UpstreamReading",)) as (outer, calls),
        ):
            due = inner(lambda: answer_clock.reached(deadline))
            seen = projected(lambda: (answer_clock.reached(deadline), say(t"Seen {moments.when(MOMENT)}")))
            shares = {"itself": seen, "another": projected(seen), "asks": projected(lambda: (due(), ""))}
            both = outer(lambda name: shares[name]())
            for name, made in shares.items():
                with self.subTest(name), frozen(MOMENT), projection_scope():
                    made()
                    self.assertFalse(both(name)[0])
                with self.subTest(name), frozen(deadline):
                    self.assertEqual(both(name), made())
                    self.assertTrue(both(name)[0])
            self.assertEqual(len(calls), 6)

    def test_a_reader_keyed_on_an_answer_is_derived_again_only_when_that_answer_changes(self):
        with declared("test.any", reads=("core.UpstreamReading",), compared=True) as (light, _):
            held = light(lambda: UpstreamReading.objects.exists())  # noqa: PLW0108 - a function of its own, so it registers apart from the manager
            with declared("test.reader", reads=(held,)) as (reader, calls):
                read = reader(lambda: (held(),))

                self.assertEqual((read(), read(), len(calls)), ((False,), (False,), 1))
                UpstreamReading.objects.create(key="one", value={}, observed_at=MOMENT)
                self.assertEqual((read(), len(calls)), ((True,), 2))
                UpstreamReading.objects.create(key="two", value={}, observed_at=MOMENT)
                self.assertEqual((read(), len(calls)), ((True,), 2))

    def test_only_a_compared_answer_of_plain_values_keys_a_reader(self):
        with (
            declared("test.loose", reads=("core.UpstreamReading",)) as (loose, _),
            self.assertRaisesMessage(ImproperlyConfigured, "no compared derivation"),
        ):
            derivation("test.naming", reads=(loose(_readings),))
        with (
            declared("test.unordered", reads=("core.UpstreamReading",), compared=True) as (light, _),
            self.assertRaisesMessage(ImproperlyConfigured, "is compared but answered dict"),
        ):
            light(lambda: {"one": 1})()

    def test_a_refusal_caught_on_its_way_out_still_fails_the_one_asking(self):
        """A misdeclaration is the host's defect, so a source that stands in for
        what it could not read never turns one into an unreadable source."""

        with (
            declared("test.wide", reads=("core.UpstreamReading", "assets.Asset")) as (wide, _),
            declared("test.narrow", reads=("core.UpstreamReading",)) as (narrow, _calls),
            declared("test.asking", reads=("core.UpstreamReading",)) as (asking, _asked),
        ):
            inner = wide(_readings)
            outer = narrow(lambda: plugins.read_source("example.source", inner, lambda error: None))
            asker = asking(lambda: plugins.read_source("example.outer", outer, lambda error: None))

            with self.assertRaisesMessage(ImproperlyConfigured, "assets_asset"):
                outer()
            with self.assertRaisesMessage(ImproperlyConfigured, "assets_asset"):
                asker()

    def test_a_table_it_did_not_declare_is_refused_at_that_read_under_test(self):
        with declared("test.undeclared", reads=("assets.Asset",)) as (register, _calls):
            count = register(_readings)

            with self.assertRaisesMessage(ImproperlyConfigured, "'test.undeclared' reads core_upstreamreading"):
                count()

    @override_settings(SEVERINO_STRICT_READS=False)
    def test_a_table_it_did_not_declare_is_learned_and_keyed_on(self):
        """An installed extension's table cannot be named by the host. The
        first read of one is noticed, and the answer moves with it from then on."""

        with declared("test.undeclared", reads=("assets.Asset",)) as (register, calls):
            count = register(_readings)

            with self.assertLogs("severino.derivations", "INFO"):
                self.assertEqual(count(), 0)
            # Stored the first time, under a key that already moves with the table.
            self.assertEqual((count(), len(calls)), (0, 1))

            UpstreamReading.objects.create(key="example", value={}, observed_at=MOMENT)
            self.assertEqual((count(), len(calls)), (1, 2))
            self.assertEqual((count(), len(calls)), (1, 2))

    def test_a_table_only_a_composition_that_was_read_keys_nothing_of_the_next(self):
        """What a learning derivation read under one composition (an extension
        since removed) is forgotten with it, so a write there derives nothing."""

        composed = [True]
        with declared("test.learner", reads=(), learns=True) as (register, calls):
            learner = register(lambda: _readings() if composed[0] else 0)
            learner()
            composed[0] = False
            derivations.forget()
            learner()
            derived = len(calls)

            UpstreamReading.objects.create(key="example", value={}, observed_at=MOMENT)
            self.assertEqual((learner(), len(calls)), (0, derived))

    def test_who_did_each_record_is_read_only_beside_the_records(self):
        """Who did each act is read from audit rows written with its record, so
        it moves with the record's table, and a derivation reading it declares that table."""

        with declared("test.askers", reads=("assets.Asset", "auth.User")) as (register, _calls):
            askers = register(lambda: asked_by(ApprovalRequest, ()))

            with self.assertRaisesMessage(ImproperlyConfigured, ApprovalRequest._meta.db_table):
                askers()

    def test_unreadable_revisions_mean_deriving(self):
        with (
            declared("test.unread", reads=("core.UpstreamReading",)) as (register, calls),
            mock.patch("hq.platform.core.revisions.read", return_value=None),
        ):
            count = register(_readings)

            self.assertEqual((count(), count(), len(calls)), (0, 0, 2))

    def test_an_unreadable_or_unwritable_cache_means_deriving(self):
        with declared("test.cache", reads=("core.UpstreamReading",)) as (register, calls):
            count = register(_readings)
            store = caches[CACHE_ALIAS]

            with (
                mock.patch.object(store, "get", side_effect=RuntimeError("down")),
                mock.patch.object(store, "keep", side_effect=RuntimeError("down")),
                self.assertLogs("severino.derivations", "ERROR"),
            ):
                self.assertEqual((count(), count(), len(calls)), (0, 0, 2))

    def test_a_value_that_cannot_be_stored_is_still_the_answer(self):
        with declared("test.unpicklable", reads=("core.UpstreamReading",)) as (register, calls):
            answer = register(lambda: lambda: 1)

            with self.assertLogs("severino.derivations", "ERROR"):
                self.assertEqual(answer()(), 1)
            self.assertEqual(len(calls), 1)

    def test_a_name_is_declared_once(self):
        with declared("test.twice", reads=("core.UpstreamReading",)) as (register, _):
            register(_readings)
            with self.assertRaises(ImproperlyConfigured):
                derivation("test.twice", reads=("core.UpstreamReading",))(_readings)

    def test_an_answer_that_stands_no_longer_than_now_is_not_kept(self):
        with (
            declared("test.unstored", reads=("core.UpstreamReading",)) as (register, calls),
            frozen(MOMENT),
        ):
            gone = register(answer_clock.unstored)

            self.assertEqual((gone(), gone(), len(calls)), (None, None, 2))


def _seen(at: datetime) -> str:
    from ..moments import when

    return f"Seen {when(at)}"


class ClockTests(SimpleTestCase):
    def _held(self, ask, now=MOMENT):
        with frozen(now):
            frame = answer_clock.Frame(frozenset())
            with answer_clock.FRAME.set(frame):
                return ask(), frame.until

    def test_a_stored_age_is_worded_as_of_its_reading_and_refuses_to_be_fixed_in_text(self):
        from ..absence import NotRead
        from ..labels import dotted, say
        from ..moments import Age, FixedWords, Reworded, when
        from ..quoted import Quoted
        from ..tables import Cell

        seen = MOMENT - timedelta(minutes=5, seconds=20)
        kept, until = self._held(lambda: (when(seen),))

        # Kept as a value, the age holds nothing, and reads as of the moment it is read back.
        self.assertIsNone(until)
        with frozen(MOMENT + timedelta(hours=2)):
            self.assertEqual(pickle.loads(pickle.dumps(kept)), ("2\xa0hours ago",))
        # Written into other text a derivation keeps, its words would be stored stale, so it refuses.
        # So does text that quotes it, and both are quoted by a Reworded instead.
        for fresh in (partial(when, seen), partial(Reworded, _seen, seen)):
            for written in (lambda f=fresh: f"Seen {f()}", lambda f=fresh: "Seen " + f()):
                with self.assertRaises(FixedWords):
                    self._held(written)
            # A text helper handed it answers a Reworded of its own.
            joined, until = self._held(partial(lambda f: say(t"Seen {f()}"), fresh))
            self.assertIsNone(until)
            with frozen(MOMENT + timedelta(hours=2)):
                self.assertIn("2\xa0hours ago", pickle.loads(pickle.dumps(joined)))
        # A later part of a line is lowered and stays an age, where a name keeps its case.
        for said, lowered in (
            (partial(Age, "up", seen), "up 2\xa0hours"),
            (partial(Reworded, _seen, seen), "seen 2\xa0hours ago"),
        ):
            line, until = self._held(
                lambda f=said: Cell.saying(dotted("Example", f(), Quoted("Example"), NotRead("Example")))
            )
            self.assertIsNone(until)
            with frozen(MOMENT + timedelta(hours=2)):
                *said, absent = [part.text for part in pickle.loads(pickle.dumps(line)).parts]
                self.assertEqual((said, absent.head), (["Example", lowered, "Example"], "not read yet"))
        # Quoted in a Reworded, it holds nothing, and the text reads as of its reading too.
        quoted_text, until = self._held(lambda: Reworded(_seen, seen))
        self.assertEqual((quoted_text, until), ("Seen 5\xa0minutes ago", None))
        with frozen(MOMENT + timedelta(hours=2)):
            self.assertEqual(pickle.loads(pickle.dumps(quoted_text)), "Seen 2\xa0hours ago")

    def test_a_day_holds_until_local_midnight_and_a_date_worded_without_its_year_until_new_year(self):
        from ..moments import this_year, today, when_day

        day = timezone.localtime(MOMENT).date()
        midnight, new_year = (*(day + timedelta(days=1)).timetuple()[:3], 0), (day.year + 1, 1, 1, 0)
        for ask, held in ((today, midnight), (this_year, new_year), (partial(when_day, day), new_year)):
            with self.subTest(ask=ask):
                _, until = self._held(ask)
                self.assertEqual(timezone.localtime(until).timetuple()[:4], held)

    def test_days_left_agrees_with_itself_until_the_day_it_names_ends(self):
        for hours in (-60.2, -24.1, -1, 0.5, 11, 13, 35, 36.1, 37, 24 * 30 + 3):
            when = MOMENT + timedelta(hours=hours)
            days, until = self._held(partial(days_until, when))
            with self.subTest(hours=hours):
                self.assertGreater(until, MOMENT)
                just_before = until - timedelta(seconds=1)
                self.assertEqual(self._held(partial(days_until, when), just_before)[0], days)
                just_after = until + timedelta(seconds=1)
                self.assertNotEqual(self._held(partial(days_until, when), just_after)[0], days)


# One call of every derivation the host declares, over the seeded estate.
SAMPLES = {
    "page_reads.held": lambda s: _of("page_reads", "_held")(),
    "estate.topology": lambda s: _of("topology", "_derive")(cli_principal()),
    "estate.machines": lambda s: _of("machines", "machine_catalog")(),
    "estate.record_names": lambda s: _of("entity_links", "record_names")(),
    "estate.relations": lambda s: _of("topology", "relation_graph")(principal=cli_principal()),
    "estate.findings": lambda s: _of("findings.derived", "estate_findings")(principal=web_principal(s.user)),
    "estate.services": lambda s: _of("services", "_service_catalog")(),
    "estate.listed_services": lambda s: _of("service_list", "_listed")(),
    "estate.served_from": lambda s: _of("service_list", "served_from")(),
    "attention.queue": lambda s: _of("domains", "domain_attention_items")(),
    "attention.by_subject": lambda s: _of("problems", "_by_subject")(),
    "attention.standings": lambda s: _of("attention", "standings")(),
    "attention.work": lambda s: _of("dashboard", "work_queue")(),
    "attention.going": lambda s: _of("dashboard", "going")(),
    "instances.moved": lambda s: _of("instances", "_moved")(),
    "attention.count": lambda s: _of("dashboard", "waiting")(web_principal(s.user)),
    "attention.marks": lambda s: _of("action_items", "_marks")(web_principal(s.user)),
    "attention.readable": lambda s: _of("dashboard", "readable_queue")(web_principal(s.user)),
    "dashboard.sections": lambda s: _of("domains", "domain_dashboard_sections")(web_principal(s.user)),
    "dashboard.highlights": lambda s: _of("dashboard", "dashboard_highlights")(web_principal(s.user)),
    "dashboard.snapshot": lambda s: _of("dashboard", "_operating_snapshot")(web_principal(s.user)),
    "dashboard.links": lambda s: _of("outward_links", "offered_links")(),
    "automation.adopting_ends": lambda s: _of("automation_sources", "_ends")(),
    "calendar.mine": lambda s: _of("hq.domains.calendars.services", "entry_events")(*WINDOW),
    "estate.heard": lambda s: _of("derived_inputs", "judgment")(),
    "estate.removals_pending": lambda s: _of("derived_inputs", "removals_pending")(),
    "estate.renewals_pending": lambda s: _of("derived_inputs", "renewals_pending")(),
    "runs.leased": lambda s: _of("derived_inputs", "leased")(),
    "estate.reads_owed": lambda s: _of("derived_inputs", "owed")(),
    "estate.runs_asked": lambda s: _of("derived_inputs", "runs_asked")(),
    "releases.readings": lambda s: _of("release_snapshots", "charted")(),
    "estate.first_seen": lambda s: _of("derived_inputs", "first_seen_at")(),
    "estate.delivered": lambda s: _of("derived_inputs", "delivered")(),
    "estate.repositories_told": lambda s: _of("derived_inputs", "repositories_told")(),
    "estate.repositories_judged": lambda s: _of("derived_inputs", "repositories_judged")(),
    "estate.drift_near": lambda s: _of("derived_inputs", "drift_near")(),
    "agents.blocked": lambda s: _of("derived_inputs", "blocked")(),
    "people.accounts": lambda s: _of("derived_inputs", "accounts")(),
    **{
        f"calendar.{name}": (lambda s, name=name: _of("calendar_sources", f"{name[:-1]}_events")(*WINDOW))
        for name in ("certificates", "registrations", "deploys", "containers", "changes")
    },
}


def _of(module: str, name: str):
    from importlib import import_module

    return getattr(import_module(module if module.startswith("hq.") else f"hq.platform.application.{module}"), name)


# Served at a name, as production is, so HQ's own service is listed and each
# derivation that reaches its health reads HQ's own findings.
@override_settings(SEVERINO_SITE_HOST=HQ, ALLOWED_HOSTS=[HQ])
class DeclaredDerivationTests(TestCase):
    """Every host derivation, held to what it declared."""

    @classmethod
    def setUpTestData(cls):
        cls.seeded = seed(0.05)
        # A declaration seen drifting, whose facts read what happened near then.
        declare(
            "example-drifted",
            "cloudflare.dns_record",
            conditions=stamped([], [{"type": "Drifted", "status": True}], now=timezone.now() - timedelta(hours=1)),
        )

    def _run(self, name: str):
        with host_only(), projection_scope():
            return SAMPLES[name](self.seeded)

    def test_every_derivation_has_a_sample_and_reads_only_what_it_declared(self):
        # Derived afresh, so a read it did not declare is refused here.
        with uncached():
            for name in SAMPLES:
                self._run(name)
        # A section's providers and finding rules are derivations the host
        # declares as it meets them, which learn what they read
        # (``test_provided`` holds those), and an extension declares its own
        # from its package through the SDK.
        host = {
            name
            for name, declared in DERIVATIONS.items()
            if declared.compute.__module__.partition(".")[0] == "hq"
            and not declared.learns
            and not name.startswith("test.")
        }

        self.assertEqual(host, set(SAMPLES))

    def test_each_reads_the_clock_only_through_the_primitives(self):
        """Each holds what it reads: ``reached``, ``as_of``, ``today``, an ``Age``, ``expiry.days_until``."""

        now, host = timezone.now, str(settings.BASE_DIR / "hq")
        primitives = {
            each.__file__ for each in (answer_clock, derivations, derived_store, derived_cache, moments, expiry)
        }
        direct = set()

        def read():
            caller = sys._getframe(1)
            while caller.f_code.co_filename == timezone.__file__:
                caller = caller.f_back
            where = caller.f_code.co_filename
            # A test's clock stands in for the cache's, which stamps what it stores.
            ours = where.startswith(host) and not where.endswith("testing.py")
            if answer_clock.FRAME.get() is not None and ours and where not in primitives:
                direct.add(f"{where.removeprefix(host)}:{caller.f_lineno}")
            return now()

        with mock.patch.object(timezone, "now", read):
            for name in SAMPLES:
                self._run(name)

        self.assertEqual(direct, set(), "each reads the clock inside a derivation")

    def test_each_answer_is_stored_and_served_back_equal(self):
        # Held still, since a length of time reads on between the two asks.
        self.enterContext(frozen())
        for name in SAMPLES:
            with self.subTest(derivation=name):
                first = self._run(name)
                with counting() as (ran, served):
                    second = self._run(name)
                self.assertEqual(ran, {})
                self.assertEqual(served[name], 1)
                self.assertEqual(second, first)
                pickle.dumps(first)


class ActionItemCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.seeded = seed(0.05)

    def setUp(self):
        self.client.force_login(self.seeded.user)
        self.enterContext(host_only())
        self.enterContext(frozen())
        self.url = reverse("action_item_count")

    def test_the_validator_names_the_count_and_whose_it_is(self):
        from hq.platform.application.dashboard import work_queue

        def ask(etag):
            return self.client.get(self.url, headers={"if-none-match": etag})

        first = self.client.get(self.url)
        etag, count = first.headers["ETag"], first.context["profile_action_count"]
        self.assertEqual(first.headers["Cache-Control"], "private, no-cache")
        # A write that leaves the count as it was is still "not modified".
        ManagedResource.objects.update(key=F("key"))
        self.assertEqual(ask(etag).status_code, 304)

        with projection_scope():
            item = work_queue()[0]
        ActionItemRead.objects.create(
            user=self.seeded.user, key=item["key"], revision=item["revision"], read_at=timezone.now()
        )
        again = ask(etag)
        self.assertEqual((again.status_code, again.context["profile_action_count"]), (200, count - 1))

        operator(self.client)
        self.assertEqual(ask(again.headers["ETag"]).status_code, 200)
