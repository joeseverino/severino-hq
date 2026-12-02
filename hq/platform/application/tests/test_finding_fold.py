"""One item per cause, each saying why: what follows from a standing finding is said beneath it."""

from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone

from hq.platform.core.testing import READER

from ..attention import readable_by
from ..dashboard import finding_rows
from ..findings.fold import beneath_causes, finding_key
from ..findings.model import Finding, matter_key
from ..security import Capability
from ..tone import Tone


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


class SinceTests(SimpleTestCase):
    def test_a_finding_stands_since_no_later_than_the_reading_that_saw_it(self):
        read = timezone.now() - timedelta(hours=3)

        found = finding("example-read", observed_at=read, since=read + timedelta(hours=2))

        self.assertEqual(found.since, read)
