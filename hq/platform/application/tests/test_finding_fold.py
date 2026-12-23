"""One item per cause, each saying why: what follows from a standing finding is said beneath it."""

from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.application.contracts import Closed
from hq.platform.core.testing import READER

from ..action_links import Press
from ..attention import readable_by
from ..automation_runs import capability_name
from ..dashboard import finding_rows
from ..findings.fold import beneath_causes, finding_key, one_per_cause
from ..findings.model import Finding, Level, matter_key
from ..findings.steps import Do, Plays, Yours
from ..plugins import gather_attention
from ..references import Kind
from ..security import Capability
from ..tone import Tone
from .procedures import APP, DB, Supply, manifest

HOST = Kind.MACHINE.of("example-host")
GATED = (Capability.MANAGE_INFRASTRUCTURE,)


def finding(rule: str, subject: str = HOST, **fields) -> Finding:
    said = {"claim": f"Example {rule}", "crossed": Level(Tone.SERIOUS), "gist": "Example reason.", **fields}
    return Finding(rule=rule, subject=subject, **said)


class BeneathCausesTests(SimpleTestCase):
    def test_a_loop_of_causes_leaves_its_first_finding_standing(self):
        first = finding("example-first", follows=(matter_key("example-second", HOST),))
        second = finding("example-second", follows=(matter_key("example-first", HOST),))

        (item,) = beneath_causes((first, second))

        self.assertEqual(finding_key(item), finding_key(first))
        self.assertEqual(item.consequences, (second,))

    def test_a_reader_is_told_only_the_part_of_a_chain_it_may_read(self):
        def told(cause: tuple[str, ...], consequence: tuple[str, ...]) -> list:
            root = finding("example-mount", read_capabilities=cause)
            follows = (matter_key("example-mount", HOST),)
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


class OneCauseTests(TestCase):
    """One rule saying the same of several things is one item naming how many,
    which keeps their press where their rule's playbook runs on each."""

    def alike(self, name: str, rule: str = "example-release", **fields) -> Finding:
        remedy = Yours(Do("Example step.", label="Example step"), "Example.")
        said = {"claim": f"Example {rule}", "crossed": Level(Tone.ATTENTION), "remedy": remedy, **fields}
        return finding(rule, Kind.MACHINE.of(name), **said)

    def queued(self, *findings: Finding) -> list[dict]:
        """The rows the queue gathers of ``findings`` from one source."""

        gathered = gather_attention((("hq.example", "Example", lambda: findings, ()),))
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

    def test_a_playbook_each_machine_runs_is_one_run_over_them_all_and_else_each_takes_its_own_step(self):
        class Asks(Closed):
            pass

        Supply(self, manifest(id="example.update", input_type=Asks, fixes=("example-release",)))
        name = capability_name("example.update")
        plays = Plays(Do("Example update.", label="Example update"))

        (cause,) = one_per_cause(
            [self.alike(host, steps=(Press(name, given={"hosts": (host,)}),), remedy=plays) for host in (APP, DB)]
        )
        (press,) = cause.presses
        self.assertEqual((press.capability, press.given["hosts"]), (name, (APP, DB)))

        (apart,) = one_per_cause(
            [self.alike(host, steps=(Do(f"Example step on {host}.", label="Example step"),)) for host in (APP, DB)]
        )
        self.assertEqual([step.text for step in apart.steps], ["Each machine has its own step."])
