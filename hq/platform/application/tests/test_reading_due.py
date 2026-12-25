"""Every kind whose reads are stored rows, driven through days of them with the clock held."""

from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.calendars import feeds
from hq.domains.control_plane.observations import read_together
from hq.domains.control_plane.observations.calendar import FEED_KIND
from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, PROFILE_KIND, REPOSITORY_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.example_estate.names import GITHUB
from hq.platform.core.example_estate.testing import throwaway_media

from .. import (
    cadence,
    dependency_updates,
    github_profile,
    github_repositories,
    read_requests,
    reading_due,
    sweep,
    sweep_compare,
    sweep_verdict,
)
from ..derivation_testing import frozen
from ..freshness import RETRY_AFTER
from ..host_work import declare_readings, read_here
from ..reading_due import LEASE, Clock, own
from ..report_testing import bridged, connection_record
from ..sweep_verdict import SweepStep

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
            reading_due.declare({kind: Clock(every)})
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


# What one repository costs to read, and what the controller's fuses hold a
# pass to (``controller/providers/github_limit.go``): a repository read only
# because it is due starts under the first, any other under the second.
COST = 40
WAITS_PAST, CEILING = 75, 150
# GitHub's hour for an installation, less what HQ leaves its other users.
HOURLY = 5000 - 1000
MANY = tuple(f"example/many-{number}" for number in range(8))
DOWN, LIMITED = "adguard.rewrite", "npm.proxy_host"
SSH_UP, SSH_DOWN = "docker-host-01", "edge-01"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
# How long each day begins with somebody using HQ, and how long the one day
# does on which the channel is silent, past the hour a repository is read in.
USED, USED_UNHEARD, UNHEARD = 15 * MINUTE, 90 * MINUTE, 3

# What the controller reads by a plan of HQ's that says when.
PLANNED = {FEED_KIND: feeds, PROFILE_KIND: github_profile, DEPENDENCY_RUN_KIND: dependency_updates}


class _Estate:
    """The example estate's controller: a pass at a time, as HQ says each is
    due, its GitHub reads held to the fuses, over a week in which a service
    is down, another names when to ask again, the events' channel falls
    silent, a pass dies, and people and events ask."""

    def __init__(self, clock, began, *, by_rows):
        self.clock, self.began, self.by_rows = clock, began, by_rows
        self.held = {row.kind: row.records for row in ProviderInventory.objects.all()}
        known = self.held[REPOSITORY_KIND]
        self.held[REPOSITORY_KIND] = [*known, *({**known[0], "repository": name} for name in MANY)]
        # When each kind, repository and login was read, and what each pass spent.
        self.read: dict[tuple[str, str], list[datetime]] = {}
        self.spent: list[tuple[datetime, int]] = []
        self.moved: set[str] = set()
        # How many passes each day ran with nobody there.
        self.idle: Counter[int] = Counter()
        self.dies = False

    def at(self, *, day=0, **after):
        return self.began + timedelta(days=day, **after)

    def during(self, began, lasts):
        return began <= timezone.now() < began + lasts

    @property
    def used(self):
        day, into = divmod(timezone.now() - self.began, DAY)
        return into < (USED_UNHEARD if day == UNHEARD else USED)

    @property
    def silent(self):
        return self.during(self.at(day=UNHEARD, minutes=5), 20 * HOUR)

    def next(self):
        if self.by_rows:
            return sweep_verdict.reach().next()
        # An ask still standing rings the controller again at once.
        return timezone.now() if sweep_verdict.sweep_due()["due"] else cadence.next_due()

    def settle(self):
        """One moment of it: whoever is there uses HQ, the channel beats, and a pass runs if one is due."""

        if self.used:
            cadence.note_activity()
        if not self.silent:
            bridged("events", {"source": "worker", "events": []})
        if self.by_rows:
            began = timezone.now()
            if (at := self.next()) is not None and at <= began:
                self.run(began, self.taken(began))
        elif bridged("pass-due", None)["due"]:
            began = timezone.now()
            verdict = bridged("sweep-due", None)
            if verdict["due"]:
                self.run(began, self.told(verdict))

    def taken(self, began):
        """What the rows have a pass read: its kinds, repositories, steps and logins."""

        due = {(row.kind, row.subject) for row in reading_due.standing(sweep_verdict.reach(), began) if row.due}
        taken = reading_due.take_pass(sweep_verdict.reach(), began)
        assert taken == due and not reading_due.take_pass(sweep_verdict.reach(), began + timedelta(microseconds=1))
        kinds = {kind for kind, _subject in taken}
        steps = kinds & set(SweepStep)
        sweep_verdict.settle_steps(began, steps)
        return (
            kinds - steps,
            {name for kind, name in taken if kind == REPOSITORY_KIND and name},
            steps,
            {ref for kind, ref in taken if kind == SweepStep.CONNECTIONS and ref},
        )

    def told(self, verdict):
        """What the rules have it read."""

        read = verdict["read"]
        kinds = set(sweep_verdict.clocks()) - set(SweepStep) if read["every_kind"] else set(read["kinds"])
        # Of what events keep current, only what GitHub is asked about each time is read when nothing of it was asked.
        kinds -= {kind for kind, asked in read["subjects"].items() if not asked} - read_together((REPOSITORY_KIND,))
        repositories = read["subjects"].get(REPOSITORY_KIND)
        if repositories is None:
            plan = github_repositories.plan()["held"]
            repositories = [held["repository"] for held in plan if held["due"]]
        return kinds, set(repositories), set(verdict["steps"]), {SSH_UP, SSH_DOWN} - set(verdict["carry"])

    def run(self, began, reads):
        kinds, repositories, steps, logins = reads
        self.idle[(began - self.began) // DAY] += not self.used
        if self.dies:
            self.dies = False
            return
        self.clock.shift(RUN)
        if SweepStep.CONNECTIONS in steps:
            self.connections(began, logins)
        payload = {kind: self.report(kind, began) for kind in kinds & self.held.keys()}
        if not self.by_rows:
            self.follow_plans(payload, began)
        if REPOSITORY_KIND in payload:
            payload[REPOSITORY_KIND] = self.repositories(repositories, began)
        if self.by_rows:
            sweep_verdict.rows_reported(payload, began)
        else:
            # What a report stores of when it read, without the adoption and the findings it leads to.
            sweep._store(payload, "")
            sweep_verdict.reported(payload, "")
            read_requests.settle_read_requests()
            standing = [read.label for read in read_requests.forced_reads() if read.requested_at < began]
            assert not standing, f"a pass that dealt with every kind asked for left an ask standing: {standing}"

    def follow_plans(self, payload, began):
        """What HQ's plans have the controller leave as stored, and the run it starts when one is due."""

        for kind in payload.keys() & PLANNED.keys():
            if not PLANNED[kind].plan()["due"]:
                payload[kind] = {"ok": True, "records": [], "carried": True}
            elif kind == DEPENDENCY_RUN_KIND:
                ran = {"started_at": began.isoformat(), "finished_at": timezone.now().isoformat()}
                self.held[kind] = payload[kind]["records"] = [{**run, **ran} for run in self.held[kind]]

    def report(self, kind, began):
        if kind == DOWN and self.during(self.at(day=1), 15 * HOUR):
            return {"ok": False, "records": [], "error": "It did not answer."}
        if kind == LIMITED and self.during(self.at(day=2), HOUR):
            named = (self.at(day=2) + 3 * HOUR).isoformat()
            return {"ok": False, "records": [], "error": "It asked to wait.", "retry_at": named}
        self.read.setdefault((kind, ""), []).append(began)
        return {"ok": True, "records": self.held[kind]}

    def repositories(self, due, began):
        """What the fuses let the pass read, those an event moved first."""

        spent, unread, records = 0, [], {}
        for name in sorted(due | self.moved, key=lambda name: (name not in self.moved, self.last(name), name)):
            if spent >= (CEILING if name in self.moved else WAITS_PAST):
                unread.append(name)
                continue
            spent += COST
            self.read.setdefault((REPOSITORY_KIND, name), []).append(began)
            self.moved.discard(name)
            records[name] = {"read_at": began.isoformat()}
        self.spent.append((began, spent))
        carried = {"carried": True, "connection_ref": self.held[REPOSITORY_KIND][0]["connection_ref"]}
        return {
            "ok": True,
            "records": [
                {**each, **records[each["repository"]]}
                if each["repository"] in records
                else {**carried, "repository": each["repository"]}
                for each in self.held[REPOSITORY_KIND]
            ],
            "left_unread": unread,
        }

    def last(self, name):
        return self.read.get((REPOSITORY_KIND, name), [self.began - DAY])[-1]

    def connections(self, began, logins):
        report = []
        for ref in (SSH_UP, SSH_DOWN):
            if ref in logins:
                self.read.setdefault((SweepStep.CONNECTIONS, ref), []).append(began)
            report.append(
                connection_record(connection_ref=ref, provider="ssh", ok=ref == SSH_UP, probed=ref in logins)
                | ({} if ref in logins else {"carried": True})
            )
        bridged("connections", report)

    def happens(self):
        """What the week holds beside its hours of use, in order."""

        def push(name):
            self.moved.add(name)
            arrived = timezone.now()
            event = {"provider": "github_app", "event": "push", "subject": name, "received_at": arrived.isoformat()}
            bridged(
                "events", {"source": "worker", "events": [{**event, "delivery_id": f"{name}-{arrived.timestamp()}"}]}
            )

        def die():
            self.dies = True

        return [
            (self.at(day=0, hours=6), lambda: push(MANY[0])),
            (self.at(day=1, minutes=20), die),
            (self.at(day=2, hours=9), lambda: cadence.ask(reads=(DOWN,))),
            # As HQ restarts, and as somebody asks for a connection whose kinds keep clocks of their own.
            (self.at(day=3, hours=2), lambda: bridged("events", {"source": "host", "events": [], "reconnected": True})),
            (self.at(day=3, hours=3), lambda: cadence.ask(connection=GITHUB)),
            (self.at(day=4, hours=7), lambda: [push(name) for name in MANY]),
            (self.at(day=5, hours=5), lambda: cadence.ask(connection=SSH_DOWN)),
            (self.at(day=6, hours=4), lambda: cadence.ask(every=True)),
        ]


class PassWeekTests(TestCase):
    """What a controller's pass reads, over a week of the example estate."""

    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(throwaway_media())
        cls.enterClassContext(seeds.built("showcase"))

    def week(self, **decided):
        """A week by the rows or the rules."""

        # The estate's readings were stored as the suite's clock stood. A repository's turn in
        # the hour is its name's, so the week begins on one.
        first = (timezone.now() + 2 * HOUR).replace(minute=0, second=0, microsecond=0)
        began = first + DAY
        with ExitStack() as held, frozen(first) as clock:
            held.enter_context(mock.patch.object(cadence, "_used", None))
            held.enter_context(mock.patch.object(cadence, "_ring", return_value=True))
            estate = _Estate(clock, began, **decided)
            # The channel is heard between two moments as at them.
            held.enter_context(mock.patch.object(cadence, "falls_silent", return_value=None))
            declare_readings()
            reading_due.sync(REPOSITORY_KIND, [each["repository"] for each in estate.held[REPOSITORY_KIND]])
            # What its own plan has read was read as the estate was built.
            reading_due.settle(own(PLANNED), first - HOUR, began)
            cadence.ask(every=True)
            estate.settle()
            clock.shift(began - timezone.now())
            events = estate.happens()
            ends = estate.at(day=7)
            while timezone.now() < ends:
                while events and events[0][0] <= timezone.now():
                    events.pop(0)[1]()
                    # The pass it rings for begins after it.
                    clock.shift(timedelta(seconds=1))
                estate.settle()
                now = timezone.now()
                starts = began + ((now - began) // DAY + 1) * DAY
                due = estate.next() or ends
                at = min(starts, ends, *(at for at, _what in events[:1]), max(due, now + MINUTE))
                clock.shift(at - now)
        return estate

    def test_by_the_rows_everything_is_read_on_time_within_githubs_hour(self):
        estate = self.week(by_rows=True)

        clocks, apart = sweep_verdict.clocks(), sweep_verdict.subject_clocks()
        repositories = {each["repository"] for each in estate.held[REPOSITORY_KIND]}
        # One the fuses hold back is read by a later pass, a lease after the one before.
        held_back = len(repositories) * COST / WAITS_PAST
        troubled = {DOWN, LIMITED, DEPENDENCY_RUN_KIND}
        for (kind, subject), moments in estate.read.items():
            if kind in troubled:
                continue
            with self.subTest(kind=kind, subject=subject):
                every = (apart if subject else clocks)[kind].every
                within = [estate.began, *(at for at in moments if at > estate.began), estate.at(day=7)]
                gaps = [after - before for before, after in pairwise(within)]
                passes = held_back if subject in repositories else 1
                self.assertLessEqual(max(gaps), every + passes * (LEASE + RUN) + RUN)
        # Nobody there: an hourly retry of what is down, and what each whole read leaves.
        self.assertLess(max(estate.idle.values()), DAY / RETRY_AFTER + 2 * held_back)
        hours = Counter()
        for began, spent in estate.spent:
            hours[(began - estate.began) // HOUR] += spent
            self.assertLessEqual(spent, CEILING + COST)
        self.assertLessEqual(max(hours.values()), HOURLY)

    def test_the_rules_and_the_rows_part_only_where_they_mean_to(self):
        with self.assertNoLogs("django.dispatch", "ERROR"), self.assertLogs("severino.sweep", "INFO") as logged:
            self.week(by_rows=False)
        journal = [(line.event, line.sweep) for line in logged.records]
        parted = [said for event, said in journal if event == "sweep.difference"]
        self.assertEqual([said for said in parted if said["why"] == sweep_compare.Why.UNEXPLAINED], [])
