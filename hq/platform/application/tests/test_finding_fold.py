"""One item per cause, each saying why: what follows from a standing finding is said beneath it."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.platform.core.testing import OPERATOR, READER

from ..attention import readable_by
from ..dashboard import finding_rows
from ..findings.fold import beneath_causes, finding_key
from ..findings.model import Finding, matter_key
from ..findings.steps import Do
from ..plugins import gather_attention
from ..references import Kind
from ..security import Capability
from ..tone import Tone


def settled():
    """A remedy that is a person's, which is help enough for the queue to admit its finding."""

    from ..findings.steps import Yours

    return Yours(Do("Example step.", label="Example step"), "Example.")


def finding(rule: str, severity: Tone = Tone.SERIOUS, **fields) -> Finding:
    return Finding(
        rule=rule,
        subject="machine:example-host",
        claim=f"Example {rule}",
        severity=severity,
        explanation="Example reason.",
        **fields,
    )


def key(rule: str) -> str:
    return matter_key(rule, "machine:example-host")


class BeneathCausesTests(SimpleTestCase):
    def test_a_loop_of_causes_leaves_its_first_finding_standing(self):
        first = finding("example-first", follows=(key("example-second"),))
        second = finding("example-second", follows=(key("example-first"),))

        (item,) = beneath_causes((first, second))

        self.assertEqual(finding_key(item), key("example-first"))
        self.assertEqual(item.consequences, (second,))


class ReasonTests(SimpleTestCase):
    def test_a_finding_that_says_no_reason_is_refused(self):
        for blank in ("", "  "):
            with self.subTest(explanation=blank), self.assertRaises(ValueError):
                Finding(rule="example", subject="", claim="Example", severity=Tone.SERIOUS, explanation=blank)


class ReaderTests(SimpleTestCase):
    """A reader holding only the plain read is told what it may read of a chain."""

    def told(self, cause: tuple[str, ...], consequence: tuple[str, ...]) -> list:
        root = finding("example-mount", read_capabilities=cause)
        failed = finding("example-failed", follows=(key("example-mount"),), read_capabilities=consequence)
        return readable_by(READER, list(finding_rows("hq.findings", "Findings", beneath_causes((failed, root)))))

    def test_what_follows_from_a_cause_it_may_not_read_is_its_item(self):
        (item,) = self.told((Capability.MANAGE_INFRASTRUCTURE,), (Capability.READ,))

        self.assertEqual(item["label"], "Example example-failed")

    def test_a_cause_it_may_read_says_nothing_of_what_it_may_not(self):
        (item,) = self.told((Capability.READ,), (Capability.MANAGE_INFRASTRUCTURE,))

        self.assertEqual(item["label"], "Example example-mount")
        self.assertNotIn("Example example-failed", [fact["value"] for fact in item["facts"]])
        self.assertEqual(item["consequences"], [])


class OneCauseTests(SimpleTestCase):
    """One rule saying the same of several things is one item naming how many."""

    def alike(self, subject: str, **fields) -> Finding:
        return Finding(
            rule="example-release",
            subject=subject,
            claim="Example update available",
            severity=Tone.ATTENTION,
            explanation=f"Example reason of {subject}.",
            remedy=settled(),
            **fields,
        )

    def queued(self, *findings: Finding) -> list[Finding]:
        """What the queue gathers of ``findings`` from one source."""

        return [entry["finding"] for entry in gather_attention((("hq.example", "Example", lambda: findings, ()),))]

    def test_several_things_one_rule_says_alike_of_are_one_item_naming_each(self):
        apart = finding("example-other", Tone.ATTENTION, remedy=settled())
        alike = [self.alike(f"machine:example-{name}") for name in ("alpha", "beta", "gamma")]

        rows = sorted(
            finding_rows("hq.findings", "Findings", self.queued(alike[0], apart, *alike[1:])),
            key=lambda row: -row["count"],
        )

        self.assertEqual([row["count"] for row in rows], [3, 1])
        self.assertTrue(rows[0]["label"].startswith("3 "), rows[0]["label"])
        said = " ".join(fact["value"] for fact in rows[0]["facts"])
        for name in ("alpha", "beta", "gamma"):
            self.assertIn(f"example-{name}", said)

    def test_a_reader_is_told_only_the_things_it_may_read(self):
        gated = (Capability.MANAGE_INFRASTRUCTURE,)
        alike = [self.alike(f"machine:example-{name}", read_capabilities=gated) for name in ("alpha", "beta")]
        told = self.alike("machine:example-gamma")

        rows = readable_by(READER, list(finding_rows("hq.findings", "Findings", self.queued(*alike, told))))

        self.assertEqual([row["count"] for row in rows], [1])
        self.assertEqual(rows[0]["label"], "Example update available")
        self.assertNotIn("example-alpha", " ".join(fact["value"] for row in rows for fact in row["facts"]))


class OneStepForAllTests(TestCase):
    """A cause said of several machines keeps their press where their rule's
    playbook runs on each, as one run over them all, and else says each has its own."""

    def alike(self, machine: str, steps, **fields) -> Finding:
        return Finding(
            rule="example-release",
            subject=Kind.MACHINE.of(machine),
            claim="Example update available",
            severity=Tone.ATTENTION,
            explanation="Example reason.",
            steps=steps,
            **fields,
        )

    def test_a_playbook_each_machine_runs_is_one_run_over_them_all(self):
        from hq.platform.application.contracts import Closed

        from ..automation_runs import capability_name, run_here_url
        from ..findings.derived import offered
        from ..findings.fold import one_per_cause
        from ..findings.steps import Does, Plays
        from .procedures import APP, DB, Supply, manifest

        class Asks(Closed):
            pass

        Supply(self, manifest(id="example.update", input_type=Asks, fixes=("example-release",)))
        name = capability_name("example.update")
        members = [
            self.alike(
                host,
                offered((Does(name, url=run_here_url("example.update", (host,))),), OPERATOR),
                remedy=Plays(Do("Example update.", label="Example update")),
            )
            for host in (APP, DB)
        ]

        (cause,) = one_per_cause(members)

        (press,) = cause.presses
        self.assertEqual(press.capability, name)
        self.assertEqual(parse_qs(urlsplit(press.url).query)["hosts"], [APP, DB])

    def test_machines_whose_steps_differ_each_take_their_own(self):
        from ..findings.fold import one_per_cause

        members = [
            self.alike(host, (Do(f"Example step on {host}.", label="Example step"),))
            for host in ("example-alpha", "example-beta")
        ]

        (cause,) = one_per_cause(members)

        self.assertEqual([step.text for step in cause.steps], ["Each machine has its own step."])


class SinceTests(SimpleTestCase):
    def test_a_finding_stands_since_no_later_than_the_reading_that_saw_it(self):
        read = timezone.now() - timedelta(hours=3)

        found = finding("example-read", observed_at=read, since=read + timedelta(hours=2))

        self.assertEqual(found.since, read)
