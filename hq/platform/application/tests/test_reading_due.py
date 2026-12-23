"""Every kind whose reads are stored rows, driven through days of them with the clock held."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

from django.test import TestCase
from django.utils import timezone

from .. import reading_due
from ..derivation_testing import frozen
from ..freshness import RETRY_AFTER
from ..host_work import read_here
from ..reading_due import LEASE

LIMIT = 4
# How long each run of the walk takes to read what it took.
RUN = timedelta(minutes=1)
DAY = timedelta(days=1)
BEGAN = datetime(2026, 3, 2, 9, tzinfo=UTC)

# More than both of a moment's readers take between them.
PLAIN = tuple(f"plain-{number}" for number in range(8))
REFUSED, NAMED, GONE, UNCHANGING, NEW = "refused", "refused-until", "gone", "unchanging", "new"


class VirtualWeekTests(TestCase):
    def test_every_subject_of_every_kind_is_read_on_time_by_one_reader_within_a_runs_limit(self):
        for kind, every in read_here().items():
            with self.subTest(kind):
                self.walk(kind, every)

    def walk(self, kind, every):
        """Two readers at each due moment, over a week and at least two
        intervals: one reader dies on the second day, two subjects are refused
        for the first, one is asked for as it is read, and one leaves as
        another arrives."""

        listed = {*PLAIN, REFUSED, NAMED, GONE, UNCHANGING}
        read = {subject: [] for subject in (*listed, NEW)}
        asked = died = moved = None
        with frozen(BEGAN) as clock:
            ends = BEGAN + max(7 * DAY, 2 * every + DAY)
            reading_due.declare({kind: every})
            reading_due.sync(kind, listed)
            while (began := max(timezone.now(), reading_due.next_due((kind,)))) < ends:
                clock.shift(began - timezone.now())
                runs = [reading_due.take(kind, every, LIMIT, began) for _ in range(2)]
                taken = [subject for run in runs for subject in run.subjects]
                self.assertEqual(len(taken), len(set(taken)), "two readers took one subject")
                self.assertLessEqual(max(len(run.subjects) for run in runs), LIMIT)
                self.assertLessEqual(set(taken), listed)
                clock.shift(RUN)
                if asked is None:
                    asked = next(subject for subject in taken if subject in PLAIN)
                    reading_due.ask(kind, (asked,), timezone.now())
                if died is None and began > BEGAN + DAY and taken:
                    died = runs.pop(0).subjects
                for run in runs:
                    refused = {REFUSED: None, NAMED: began + 3 * RETRY_AFTER} if began < BEGAN + DAY else {}
                    refused = {subject: at for subject, at in refused.items() if subject in run.subjects}
                    for subject in run.subjects:
                        read[subject].append(began)
                    answered = set(run.subjects) - refused.keys() - {UNCHANGING}
                    reading_due.stored(run, answered, {UNCHANGING} & set(run.subjects))
                    reading_due.failed(run, refused, RETRY_AFTER)
                if len(read[asked]) == 1:
                    self.assertLessEqual(reading_due.next_due((kind,)), timezone.now(), "the ask is still owed")
                if moved is None and began > BEGAN + 2 * DAY:
                    moved = timezone.now()
                    listed = {*listed, NEW} - {GONE}
                    reading_due.sync(kind, listed)

            late = every + LEASE + 2 * RUN
            for subject in listed - {UNCHANGING}:
                since = moved if subject == NEW else BEGAN
                moments = [since, *read[subject], ends]
                gaps = [after - before for before, after in pairwise(moments)]
                self.assertLessEqual(max(gaps), late, subject)
                self.assertLessEqual(gaps[0], LEASE, f"{subject} was new and due at once")
            for subject in set(PLAIN) - {asked}:
                again = [after - before for before, after in pairwise(read[subject])]
                self.assertGreaterEqual(min(again), every, f"{subject} was read before it was due")
            self.assertLessEqual(read[asked][1] - read[asked][0], LEASE)
            self.assertEqual(read[REFUSED][1] - read[REFUSED][0], RUN + RETRY_AFTER)
            self.assertEqual(read[NAMED][1] - read[NAMED][0], 3 * RETRY_AFTER)
            self.assertEqual(len(read[UNCHANGING]), 1)
            self.assertLess(read[GONE][-1], moved)
            self.assertTrue(died)
