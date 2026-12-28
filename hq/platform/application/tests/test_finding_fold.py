"""One item per cause, each saying why: what follows from a standing finding is said beneath it."""

from dataclasses import replace
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.core.testing import READER, operator

from ..action_links import Press
from ..automation_runs import capability_name
from ..dashboard import finding_rows
from ..findings import rules
from ..findings.fold import beneath_causes, finding_key, one_per_cause, released
from ..findings.model import Cause, Finding, Follows, Joined, Level, matter_key
from ..findings.steps import Do, Plays, Yours
from ..notification_sources import readable_by
from ..notifications import dismiss_rows, named_rows, row_value, set_dismissed, with_dismissals
from ..plugins import gather_notifications
from ..references import Kind
from ..security import Capability, web_principal
from ..tone import Tone
from .procedures import APP, DB, Supply, manifest

HOST = Kind.MACHINE.of("example-host")
GATED = (Capability.MANAGE_INFRASTRUCTURE,)
NOTED = Level(Tone.ATTENTION)


def finding(rule: str, subject: str = HOST, **fields) -> Finding:
    said = {"claim": f"Example {rule}", "crossed": Level(Tone.SERIOUS), "gist": "Example reason.", **fields}
    return Finding(rule=rule, subject=subject, **said)


class BeneathCausesTests(SimpleTestCase):
    def test_a_loop_of_causes_leaves_its_first_finding_standing(self):
        first = finding("example-first", follows=(Cause(matter_key("example-second", HOST)),))
        second = finding("example-second", follows=(Cause(matter_key("example-first", HOST)),))

        (item,) = beneath_causes((first, second))

        self.assertEqual(finding_key(item), finding_key(first))
        self.assertEqual(item.consequences, (second,))

    def test_a_reader_is_told_only_the_part_of_a_chain_it_may_read(self):
        def told(cause: tuple[str, ...], consequence: tuple[str, ...]) -> list:
            root = finding("example-mount", read_capabilities=cause)
            follows = (Cause(matter_key("example-mount", HOST)),)
            failed = finding("example-failed", follows=follows, read_capabilities=consequence)
            return readable_by(
                READER, list(finding_rows("hq.findings", "Findings", beneath_causes((failed, root)), {}))
            )

        (alone,) = told(GATED, (Capability.READ,))
        (cause,) = told((Capability.READ,), GATED)

        self.assertEqual(alone["title"], "Example example-failed")
        self.assertEqual((cause["title"], cause["consequences"]), ("Example example-mount", []))
        self.assertNotIn("example-failed", str(cause["evidence"]))

    def test_a_finding_stands_since_no_later_than_the_reading_that_saw_it(self):
        read = timezone.now() - timedelta(hours=3)

        self.assertEqual(finding("example-read", observed_at=read, since=read + timedelta(hours=2)).since, read)


class LeavingTests(TestCase):
    """What becomes of what follows from a cause that leaves: dismissed by a
    person, held off Notifications, or withheld from its reader."""

    def setUp(self):
        self.user = operator(username="example-operator")
        self.cause = finding("example-unread", crossed=NOTED)
        self.repeats = tuple(self.follower(f"example-{number}", quiet=True) for number in range(40))
        # Quiet as they are, and one more serious than their cause.
        self.urgent = self.follower("example-urgent", quiet=True, crossed=Level(Tone.SERIOUS))
        self.said = self.follower("example-said", quiet=False)

    def follower(self, name: str, *, quiet: bool, crossed: Level = NOTED) -> Finding:
        follows = (Cause(finding_key(self.cause), quiet),)
        return finding("example-unchecked", Kind.RESOURCE.of(name), crossed=crossed, follows=follows)

    def left(self, *followers: Finding) -> list[str]:
        """What Notifications still holds, by key, once its one item for the cause and ``followers`` is dismissed."""

        (item,) = rows = list(finding_rows("hq.findings", "Findings", beneath_causes((self.cause, *followers)), {}))
        set_dismissed(self.user, [item["key"]], dismissed=True, current=rows)
        found = with_dismissals(rows, web_principal(self.user))
        return [finding_key(each["finding"]) for each in found if not each["dismissed"]]

    def test_a_dismissed_cause_takes_with_it_only_what_says_it_again(self):
        self.assertEqual(self.left(*self.repeats), [])
        self.assertEqual(self.left(*self.repeats, self.urgent), [finding_key(self.urgent)])
        self.assertEqual(self.left(*self.repeats, self.said), [finding_key(self.said)])

    def test_a_cause_held_back_or_withheld_leaves_each_thing_that_follows_from_it(self):
        gated = replace(self.cause, read_capabilities=GATED)
        followers = [replace(each, read_capabilities=(Capability.READ,)) for each in (*self.repeats, self.said)]
        (item,) = beneath_causes((gated, *followers))
        keys = [finding_key(each) for each in followers]

        self.assertEqual([finding_key(each) for each in released(item, lambda each: each.rule == gated.rule)], keys)
        told = readable_by(READER, list(finding_rows("hq.findings", "Findings", (item,), {})))
        self.assertEqual([finding_key(each["finding"]) for each in told], keys)

    def test_a_cause_stands_at_the_worst_of_what_follows_from_it_and_says_no_line_for_what_repeats_it(self):
        (item,) = beneath_causes((self.cause, *self.repeats, self.urgent, self.said))

        self.assertEqual((item.severity, item.own_severity), (Tone.SERIOUS, Tone.ATTENTION))
        self.assertEqual([label for label, _value in item.evidence].count("Causes"), 1)

    def test_a_rule_following_one_no_rule_is_or_one_that_follows_it_is_refused(self):
        def following(name: str, *causes: str):
            return replace(
                rules.RULES[0], name=name, follows=tuple(Follows(each, Joined.SAME_RECORD) for each in causes)
            )

        for said, declared in (
            ("example-gone, which no rule is", (following("example-first", "example-gone"),)),
            (
                "follow each other",
                (following("example-first", "example-second"), following("example-second", "example-first")),
            ),
        ):
            with self.subTest(said), self.assertRaisesRegex(ImproperlyConfigured, said):
                rules._consequences(declared)


class OneCauseTests(TestCase):
    """One rule saying the same of several things is one item naming how many,
    which keeps their press where their rule's playbook runs on each."""

    def alike(self, name: str, rule: str = "example-release", **fields) -> Finding:
        remedy = Yours(Do("Example step.", label="Example step"))
        said = {"claim": f"Example {rule}", "crossed": Level(Tone.ATTENTION), "remedy": remedy, **fields}
        return finding(rule, Kind.MACHINE.of(name), **said)

    def queued(self, *findings: Finding) -> list[dict]:
        """The rows Notifications gathers of ``findings`` from one source."""

        gathered = gather_notifications((("hq.example", "Example", lambda: findings, ()),))
        return list(finding_rows("hq.findings", "Findings", [entry["finding"] for entry in gathered], {}))

    def test_several_things_one_rule_says_alike_of_are_one_item_naming_each_a_reader_may_read(self):
        names = ("example-alpha", "example-beta", "example-gamma")
        rows = self.queued(*map(self.alike, names), self.alike("example-delta", "example-other"))

        (cause, _apart) = sorted(rows, key=lambda row: -row["count"])
        self.assertEqual([cause["count"], _apart["count"]], [3, 1])
        self.assertTrue(cause["title"].startswith("3 "), cause["title"])
        for name in names:
            self.assertIn(name, str(cause["evidence"]))

        gated = self.alike(names[0], read_capabilities=GATED)
        (told,) = readable_by(READER, self.queued(gated, self.alike(names[1])))
        self.assertEqual(told["count"], 1)
        self.assertNotIn(names[0], str(told["evidence"]))

    def test_a_dismissed_problem_stays_dismissed_until_it_is_worse_however_it_is_grouped_or_worded(self):
        user = operator(username="example-operator")

        def waits(*findings: Finding) -> list[tuple[str, int]]:
            """Each row that still waits: what it is about, and how many it stands for."""

            told = with_dismissals(self.queued(*findings), web_principal(user))
            return [(each["finding"].subject, each["count"]) for each in told if not each["dismissed"]]

        alpha, beta, gamma = map(self.alike, ("example-alpha", "example-beta", "example-gamma"))
        (row,) = self.queued(alpha, beta)
        dismiss_rows(user, named_rows([row_value(row)]))

        apart = [
            replace(each, steps=(Do(f"Example step on {each.subject}.", label="Example step"),))
            for each in (alpha, beta)
        ]
        for said, findings, expected in (
            ("as it was", (alpha, beta), []),
            ("one of them gone", (beta,), []),
            ("worded another way", [replace(each, claim="Example reworded") for each in (alpha, beta)], []),
            ("each settled its own way", apart, []),
            ("one more", (alpha, beta, gamma), [(gamma.subject, 1)]),
            ("one worse", (replace(alpha, crossed=Level(Tone.SERIOUS)), beta), [(alpha.subject, 1)]),
        ):
            with self.subTest(said):
                self.assertEqual(waits(*findings), expected)

        set_dismissed(user, [row["key"]], dismissed=False, current=self.queued(alpha, beta))
        self.assertEqual(waits(alpha, beta), [("", 2)])

    def test_a_playbook_each_machine_runs_is_one_run_over_them_all_and_two_steps_are_two_items(self):
        Supply(self, manifest(id="example.update", inputs={}, fixes=("example-release",)))
        name = capability_name("example.update")
        plays = Plays(Do("Example update.", label="Example update"))

        # Each the row of a workflow instance of its own, as a restart is.
        (cause,) = one_per_cause(
            self.alike(host, steps=(Press(name, given={"hosts": (host,)}),), remedy=plays, instance=f"example:{host}")
            for host in (APP, DB)
        )
        (press,) = cause.presses
        self.assertEqual((press.capability, press.given["hosts"]), (name, (APP, DB)))

        apart = [self.alike(host, steps=(Do(f"Example step on {host}.", label="Example step"),)) for host in (APP, DB)]
        self.assertEqual(one_per_cause(apart), tuple(apart))
