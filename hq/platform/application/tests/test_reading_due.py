"""Every kind whose reads are stored rows, driven through days of them with the clock held."""

from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationHost, OperationRequest
from hq.domains.control_plane.observations.calendar import FEED_KIND
from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, PROFILE_KIND, REPOSITORY_KIND
from hq.domains.control_plane.observations.host import CONTAINER_CHANGED, UNIT_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters.github_account import ACCOUNT_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core import seeds
from hq.platform.core.example_estate.automation import PACKAGE_UPGRADE
from hq.platform.core.example_estate.names import EDGE, GITHUB, MACHINE
from hq.platform.core.example_estate.testing import as_production
from hq.platform.core.testing import claimed, declare, thrown_away

from .. import cadence, read_requests, reading_due, sweep, sweep_verdict
from ..asks import DONE, QUEUED
from ..automation_runs import resource_key
from ..claims import release_lapsed
from ..controller import ControllerReport, report_operation, schedule_automatic_operations
from ..derivation_testing import frozen
from ..host_work import declare_readings, read_here
from ..inbound_flow import LANDED, Arrived
from ..inbound_reads import events, item_of
from ..linked_accounts import keep_grant
from ..reading_due import LEASE, RETRY_LATEST, RETRY_SOONEST, Clock, own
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
                    refused = {REFUSED: None, NAMED: began + 3 * RETRY_LATEST} if began < BEGAN + DAY else {}
                    refused = {subject: at for subject, at in refused.items() if subject in run.subjects}
                    for subject in run.subjects:
                        read[subject].append(began)
                    answered = set(run.subjects) - refused.keys() - {UNCHANGING}
                    reading_due.stored(run, answered, {UNCHANGING} & set(run.subjects))
                    reading_due.refused(run, refused)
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
            tries = [after - before for before, after in pairwise(at for at in read[REFUSED] if at < BEGAN + DAY)]
            self.assertEqual(tries[0], RETRY_SOONEST)
            self.assertLessEqual(max(tries), RETRY_LATEST + RUN)
            self.assertLess(len(tries), DAY / RETRY_LATEST + 5, "each wait is as long as all before it")
            self.assertEqual(read[NAMED][1] - read[NAMED][0], 3 * RETRY_LATEST)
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
DOWN, LIMITED = "adguard.rewrite", "tailscale.device"
SSH_UP, SSH_DOWN = "docker-host-01", "edge-01"
CONTROLLER = "example-controller"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
# When the container that serves the connection containers are read through
# begins to die and start each minute, how long that connection does not
# answer, when somebody asks for a read meanwhile, and how long it goes on.
CRASHES, UNANSWERED, PRESSED = {"day": 5, "hours": 9}, 150 * MINUTE, 40 * MINUTE
CRASHED = UNANSWERED + 10 * MINUTE
# When it restarts once, and how long the connection is away.
RESTARTS, AWAY = {"day": 5, "hours": 15}, MINUTE / 2
# When a run begins that changes HQ's machine, whose worker stops
# reporting, and how long it holds the machine as its containers change each minute.
UPDATES, UPDATING = {"day": 6, "hours": 10}, 12 * MINUTE
# When a pass is asked to connect somebody's GitHub account, which it then reads.
CONNECTS, CONNECTING = {"day": 4, "hours": 2}, "example-person"
# How long each day begins with somebody using HQ, and how long the one day
# does on which the channel is silent, past the hour a repository is read in.
USED, USED_UNHEARD, UNHEARD = 15 * MINUTE, 90 * MINUTE, 3

# What keeps a clock of its own.
SLOWER = (FEED_KIND, PROFILE_KIND, DEPENDENCY_RUN_KIND)


def container_told():
    """How the read the last container's event asked for stands."""

    last = events().filter(event="docker.container.start").latest("applied_at")
    return LANDED.of(Arrived.of(item_of(last))).standing


class _Estate:
    """The example estate's controller: a pass at a time, as HQ says each is
    due, its GitHub reads held to the fuses, over a week in which a service
    is down, another names when to ask again, the events' channel falls
    silent, a pass dies, a container dies and starts each minute, by itself
    and under a run, and people and events ask."""

    def __init__(self, clock, began):
        self.clock, self.began = clock, began
        self.held = {row.kind: row.records for row in ProviderInventory.objects.all()}
        known = self.held[REPOSITORY_KIND]
        self.held[REPOSITORY_KIND] = [*known, *({**known[0], "repository": name} for name in MANY)]
        # When each kind, repository and login was read, and what each pass spent.
        self.read: dict[tuple[str, str], list[datetime]] = {}
        # When a pass tried to read the containers while their connection did not answer.
        self.refused: list[datetime] = []
        self.spent: list[tuple[datetime, int]] = []
        self.moved: set[str] = set()
        # What the last pass to ask GitHub left unread for its allowance.
        self.left: list[str] = []
        # How many passes each day ran with nobody there.
        self.idle: Counter[int] = Counter()
        self.dies = False
        # The work asked of the next pass, and when each account's profile was first read.
        self.queued: list[Callable[[], object]] = []
        self.profiles: dict[str, datetime] = {}
        self.events = self.happens()

    def deliver(self):
        """What has happened by now, each told as it did."""

        while self.events and self.events[0][0] <= timezone.now():
            self.events.pop(0)[1]()
            # The pass it rings for begins after it.
            self.clock.shift(timedelta(seconds=1))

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
        return sweep_verdict.reach().next()

    def settle(self):
        """One moment of it: whoever is there uses HQ, the channel beats, and a pass runs if one is due."""

        if self.used:
            cadence.note_activity()
        if not self.silent:
            bridged("events", {"source": "worker", "events": []})
        # What was asked of the pass itself is done before it asks what to read.
        while self.queued:
            self.queued.pop()()
        began, owed = timezone.now(), self.next() <= timezone.now()
        assert bool(sweep_verdict.why_due()) == owed
        verdict = bridged("sweep-due", None, controller_id=CONTROLLER)
        assert verdict["due"] == owed, "a pass is due exactly when a row is"
        if owed:
            again = bridged("sweep-due", None, controller_id="another")
            assert not again["due"], f"a second pass took what the first had: {again}"
            self.run(began, verdict)

    def run(self, began, verdict):
        read, steps, plan = verdict["read"], set(verdict["steps"]), verdict["plan"]
        held = {each["repository"]: each["due"] for each in plan["github_repositories"]["held"]}
        # One HQ holds no record of is read as one that moved.
        self.moved |= set(MANY) - held.keys()
        self.idle[(began - self.began) // DAY] += not self.used
        if self.dies:
            self.dies = False
            return
        self.clock.shift(RUN)
        self.deliver()
        if SweepStep.CONNECTIONS in steps:
            self.connections(began, {SSH_UP, SSH_DOWN} - set(verdict["carry"]))
        payload = {kind: self.report(kind, began) for kind in self.held.keys() & read["kinds"]}
        if REPOSITORY_KIND in payload:
            due = {name for name, due in held.items() if due}
            payload[REPOSITORY_KIND] = self.repositories(due | set(read["subjects"].get(REPOSITORY_KIND, ())), began)
        if PROFILE_KIND in payload:
            self.profiles |= {
                login: began for login in plan["github_profiles"]["accounts"] if login not in self.profiles
            }
        # What a report stores of when it read, without the adoption and the findings it leads to.
        sweep._store(payload, CONTROLLER)
        self.left = payload.get(REPOSITORY_KIND, {}).get("left_unread", self.left)
        asked = [each for each in read_requests.asked_reads() if each.requested_at < began]
        standing = [each.label for each in asked if each.subject not in self.left]
        assert not standing, f"a pass that dealt with every kind asked for left an ask standing: {standing}"

    def report(self, kind, began):
        if kind == DOWN and self.during(self.at(day=1), 15 * HOUR):
            return {"ok": False, "records": [], "error": "It did not answer."}
        if kind == LIMITED and self.during(self.at(day=2), HOUR):
            named = (self.at(day=2) + 3 * HOUR).isoformat()
            return {"ok": False, "records": [], "error": "It asked to wait.", "retry_at": named}
        away = ((self.at(**CRASHES), UNANSWERED), (self.at(**RESTARTS), AWAY))
        if kind in CONTAINER_CHANGED and any(since <= began < since + lasts for since, lasts in away):
            if kind == CONTAINER_KIND:
                self.refused.append(began)
            return {"ok": False, "records": [], "error": "It did not answer."}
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
        bridged("connections", report, controller_id=CONTROLLER)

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

        def connect():
            person = get_user_model().objects.create_user("connecting")
            work = ManagedResource(kind=ACCOUNT_KIND, spec={"person": person.pk, "wants": "connect"})
            account = {"id": 4242, "login": CONNECTING}
            keep_grant(
                OperationRequest(resource=work), {"person": person.pk, "was": None, "now": "", "account": account}
            )

        def crash():
            arrived = timezone.now()
            event = {"provider": "host", "subject": "example-app", "received_at": arrived.isoformat()}
            told = [
                {**event, "event": f"docker.container.{action}", "delivery_id": f"{arrived.timestamp()}-{action}"}
                for action in ("die", "start")
            ]
            bridged("events", {"source": "host", "events": told})

        def fail():
            arrived = timezone.now()
            event = {"provider": "host", "event": "unit.job.failed", "subject": "example.service"}
            told = {**event, "delivery_id": f"{arrived.timestamp()}-unit", "received_at": arrived.isoformat()}
            bridged("events", {"source": "host", "events": [told]})

        def update(host):
            run = OperationRequest.objects.create(
                resource=ManagedResource.objects.get(key=resource_key(PACKAGE_UPGRADE)),
                action=OperationRequest.Action.RUN,
                attempt_count=1,
                input={"hosts": [host]},
                idempotency_key=f"example-{host}",
                **claimed(until=timezone.now() + UPDATING),
            )
            OperationHost.objects.create(operation=run, host=host)

        @transaction.atomic
        def lapse():
            release_lapsed(timezone.now())

        crashes, restarts, updates = self.at(**CRASHES), self.at(**RESTARTS), self.at(**UPDATES)
        happens = [
            # What the estate's own workers held is let go.
            (self.began, lapse),
            # A run on another machine holds back nothing HQ's own tells.
            (restarts - MINUTE, lambda: update(EDGE)),
            (updates, lambda: update(MACHINE)),
            *((updates + (minute + 0.5) * MINUTE, crash) for minute in range(UPDATING // MINUTE)),
            (updates + UPDATING / 4, fail),
            (updates + UPDATING / 2, lambda: setattr(self, "waiting", container_told())),
            *((at + UPDATING, lapse) for at in (restarts, updates)),
            *((crashes + minute * MINUTE, crash) for minute in range(CRASHED // MINUTE)),
            (crashes + PRESSED + MINUTE / 2, lambda: cadence.ask(reads=CONTAINER_CHANGED)),
            # It answers again as its next event is told.
            *((restarts + minute * 2 * MINUTE, crash) for minute in range(2)),
            (self.at(day=0, hours=6), lambda: push(MANY[0])),
            (self.at(day=1, minutes=20), die),
            (self.at(**CONNECTS), lambda: self.queued.append(connect)),
            (self.at(day=2, hours=9), lambda: cadence.ask(reads=(DOWN,))),
            # As HQ restarts, and as somebody asks for a connection whose kinds keep clocks of their own.
            (self.at(day=3, hours=2), lambda: bridged("events", {"source": "host", "events": [], "reconnected": True})),
            (self.at(day=3, hours=3), lambda: cadence.ask(connections=(GITHUB,))),
            (self.at(day=4, hours=7), lambda: [push(name) for name in MANY]),
            (self.at(day=5, hours=5), lambda: cadence.ask(connections=(SSH_DOWN,))),
            (self.at(day=6, hours=4), lambda: cadence.ask(every=True)),
        ]
        return sorted(happens, key=lambda each: each[0])


class PassWeekTests(TestCase):
    """What a controller's pass reads, over a week of the example estate."""

    @classmethod
    def setUpTestData(cls):
        cls.enterClassContext(as_production())
        cls.enterClassContext(seeds.built("showcase"))

    def week(self):
        # The estate's readings were stored as the suite's clock stood.
        first = (timezone.now() + 2 * HOUR).replace(minute=0, second=0, microsecond=0)
        began = first + DAY
        with ExitStack() as held, frozen(first) as clock:
            held.enter_context(mock.patch.object(cadence, "_used", None))
            held.enter_context(mock.patch.object(cadence, "_ring", return_value=True))
            estate = _Estate(clock, began)
            # The channel is heard between two moments as at them.
            held.enter_context(mock.patch.object(cadence, "falls_silent", return_value=None))
            declare_readings()
            reading_due.sync(REPOSITORY_KIND, [each["repository"] for each in estate.held[REPOSITORY_KIND]])
            reading_due.settle(own(SLOWER), first - HOUR, began)
            cadence.ask(every=True)
            estate.settle()
            clock.shift(began - timezone.now())
            ends = estate.at(day=7)
            while timezone.now() < ends:
                estate.deliver()
                estate.settle()
                now = timezone.now()
                starts = began + ((now - began) // DAY + 1) * DAY
                due = estate.next() or ends
                at = min(starts, ends, *(at for at, _what in estate.events[:1]), max(due, now + timedelta(seconds=1)))
                clock.shift(at - now)
        return estate

    def test_everything_is_read_on_time_within_githubs_hour(self):
        """An event of what keeps failing is read once it has waited as long
        as the failing had lasted, a person's ask at once, and one that
        answers again with the next event. What a run changes on HQ's machine
        is read once it ends, though its worker was lost."""

        estate = self.week()

        crashes, restarts = estate.at(**CRASHES), estate.at(**RESTARTS)
        pressed = crashes + PRESSED + MINUTE / 2
        *tries, restarted = estate.refused
        first, *_ = tries
        # One pass is under way at a time, and starts with what comes due.
        slack = 2 * (RUN + MINUTE)
        for before, after in pairwise(tries):
            waited = min(before - first, RETRY_LATEST)
            if not before < pressed <= after:
                self.assertGreaterEqual(after - before, waited)
            self.assertLessEqual(after - before, max(waited, MINUTE) + slack)
        self.assertLessEqual(min(at for at in tries if at >= pressed) - pressed, RUN + MINUTE)
        read = estate.read[CONTAINER_KIND, ""]
        self.assertLessEqual(min(at for at in read if at > first) - crashes, UNANSWERED + RETRY_LATEST + slack)
        self.assertLessEqual(min(at for at in read if at > restarted) - restarts, 2 * MINUTE + slack)

        updates = estate.at(**UPDATES)
        ended, failed = updates + UPDATING, updates + UPDATING / 4
        self.assertFalse([at for at in read if updates <= at < ended], "containers were read while a run changed them")
        self.assertLessEqual(min(at for at in read if at >= ended) - ended, slack)
        self.assertLessEqual(min(at for at in estate.read[UNIT_KIND, ""] if at >= failed) - failed, slack)
        self.assertEqual(estate.waiting.state, QUEUED)
        self.assertIn(MACHINE, estate.waiting.note, "a read held for a run does not say which")
        self.assertEqual(container_told().state, DONE)

        self.assertLessEqual(estate.profiles[CONNECTING] - estate.at(**CONNECTS), slack)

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
        # Nobody there: a retry of each thing that is down, hourly in the end, and what each whole read leaves.
        self.assertLess(max(estate.idle.values()), len((DOWN, SSH_DOWN)) * DAY / RETRY_LATEST + 5 + 2 * held_back)
        hours = Counter()
        for began, spent in estate.spent:
            hours[(began - estate.began) // HOUR] += spent
            self.assertLessEqual(spent, CEILING + COST)
        self.assertLessEqual(max(hours.values()), HOURLY)


class NothingAnsweredTests(TestCase):
    """What gave no answer is read again within minutes, since it may answer with nobody's act."""

    def test_a_connection_that_did_not_answer_is_probed_again_until_it_does(self):
        with frozen() as clock:
            declare_readings()
            for ok, again in ((False, True), (False, True), (True, False)):
                begun = sweep_verdict.begin(CONTROLLER)
                probe = connection_record(connection_ref="forgejo", provider="forgejo", ok=ok, probed=True)
                bridged("connections", [probe], controller_id=CONTROLLER)
                self.assertIn(SweepStep.CONNECTIONS, begun["steps"])
                clock.shift(2 * RETRY_SOONEST)
                steps = {row.kind for row in reading_due.due(sweep_verdict.reach(), timezone.now())}
                self.assertEqual(SweepStep.CONNECTIONS in steps, again)

    def test_an_apply_nothing_answered_is_tried_again_and_a_refused_one_waits_for_its_interval(self):
        for unreachable in (True, False):
            with self.subTest(unreachable=unreachable), thrown_away(), frozen() as clock:
                declare("pocket-id-api", "pocket_id.api", generation=1)
                schedule_automatic_operations(CONTROLLER)
                queued = OperationRequest.objects.get()
                OperationRequest.objects.filter(pk=queued.pk).update(**claimed(CONTROLLER))
                report = ControllerReport(success=False, observed_generation=1, unreachable=unreachable)
                report_operation(str(queued.pk), report, controller_id=CONTROLLER)
                clock.shift(2 * RETRY_SOONEST)
                schedule_automatic_operations(CONTROLLER)
                waiting = OperationRequest.objects.filter(state=OperationRequest.State.QUEUED)
                self.assertEqual(waiting.exists(), unreachable)
