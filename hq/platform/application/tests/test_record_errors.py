"""A record that is not there, or has moved on, is answered as itself.

Every record domain raises ``RecordNotFound`` and ``RecordConflict``; a
capability answers them as ``not_found`` and ``conflict``, in host-written
words that carry nothing the request sent.
"""

import re
import tempfile
from datetime import date
from pathlib import Path

from django.test import SimpleTestCase, TestCase, tag

from hq.domains.assets.models import Asset
from hq.domains.calendars.models import Entry
from hq.domains.jobs.models import Job
from hq.domains.projects.models import Project
from hq.domains.receipts.models import Receipt
from hq.platform.core.testing import operator

from ..capabilities import capability_registry, execute_capability
from ..command_forms import one_type
from ..integration_specs import TARGET_KINDS, capability_fields, capability_schema
from ..security import web_principal
from .writers import keyed

# Distinctive enough that finding it in a message can only mean it was echoed.
SENT = "sent-by-the-caller-7f3a"
SENT_UID = "0b7e9c2e-7f3a-4c1d-9a55-3d2f6c1b8e40"
SENT_ID = 7_340_219
# Commands that find no record missing: a message already gone is what its delete asks for, and a client is granted
# before HQ has heard from it.
NEEDS_NO_RECORD = frozenset({"contact.submission.delete", "agent.grant.set"})


def _answered(field):
    """A value a required ``field`` takes: one it offers, else one of its type; None for a shape of its own."""

    schema = one_type(field)
    of_its_type = {"boolean": True, "string": SENT, "integer": 1, "number": 1, "array": []}
    return schema["enum"][0] if "enum" in schema else of_its_type.get(schema.get("type"))


class RecordRefusalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Signed in, as every command may be asked.
        cls.principal = web_principal(operator())

    def refused(self, name, payload, *, target=None, expected_updated_at=None):
        result = execute_capability(
            name,
            keyed(payload),
            principal=self.principal,
            target=target,
            expected_updated_at=expected_updated_at,
        )
        self.assertFalse(result["ok"], result)
        return result["error"]

    def test_a_missing_record_is_not_found_and_names_nothing_sent(self):
        # Every command that acts on a record, sent what it requires.
        cases = [spec for spec in capability_registry() if spec.target_kind and spec.name not in NEEDS_NO_RECORD]
        self.assertTrue(cases, "no command acts on a record")
        for spec in cases:
            whole = capability_fields(spec)
            answers = {name: _answered(whole[name]) for name in capability_schema(spec).get("required", ())}
            payload = {name: value for name, value in answers.items() if value is not None}
            for target in (
                (SENT, SENT_UID, str(SENT_ID)) if TARGET_KINDS[spec.target_kind].coerce is str else (SENT_ID,)
            ):
                with self.subTest(spec.name, target=target):
                    sent = {**payload, "confirm": str(target)} if "confirm" in payload else payload
                    error = self.refused(spec.name, sent, target=target)
                    self.assertEqual(error["code"], "not_found")
                    self.assertNotIn(str(target), error["message"])
        self.assertFalse(Job.objects.exists())

    def test_a_missing_related_record_is_not_found_and_names_nothing_sent(self):
        error = self.refused("asset.create", {"item_name": "Server", "related_projects": [SENT]})

        self.assertEqual(error["code"], "not_found")
        self.assertNotIn(SENT, error["message"])
        self.assertFalse(Asset.objects.exists())
        # A field a record's own rule finds naming nothing is named beside its refusal.
        paid = {"date": "2026-03-01", "vendor": "A", "item": "B", "paid_from": f"project:{SENT}"}
        error = self.refused("expense.create", paid)
        self.assertEqual((error["code"], error["details"]), ("not_found", {"paid_from": ["not_found"]}))
        self.assertNotIn(SENT, error["message"])

    def test_a_stale_write_is_a_conflict_and_changes_nothing(self):
        Project.objects.create(name="Changed elsewhere", slug=SENT)
        stale = "2000-01-01T00:00:00+00:00"

        for name, payload in (("project.update", {"name": "Stale"}), ("project.delete", {"confirm": SENT})):
            with self.subTest(name):
                error = self.refused(name, payload, target=SENT, expected_updated_at=stale)
                self.assertEqual(error["code"], "conflict")
                self.assertNotIn(SENT, error["message"])
        self.assertEqual(Project.objects.get(slug=SENT).name, "Changed elsewhere")

    def test_a_stale_write_names_the_record_it_holds(self):
        stale = "2000-01-01T00:00:00+00:00"
        entry = Entry.objects.create(title="Patch the host", starts_on=date(2026, 10, 20))
        receipt = Receipt.objects.create(file="receipts/example.pdf", vendor="Example")
        cases = {
            "calendar.entry.update": ({"title": "Stale", "starts_on": "2026-10-20"}, str(entry.uid), "event"),
            "receipt.update": ({"vendor": "Stale"}, receipt.pk, "receipt"),
        }
        for name, (payload, target, word) in cases.items():
            with self.subTest(name):
                error = self.refused(name, payload, target=target, expected_updated_at=stale)
                self.assertEqual(error["code"], "conflict")
                self.assertIn(word, error["message"])
        self.assertEqual(Entry.objects.get(pk=entry.pk).title, "Patch the host")
        self.assertEqual(Receipt.objects.get(pk=receipt.pk).vendor, "Example")

    def test_a_current_write_runs(self):
        project = Project.objects.create(name="HQ", slug="hq")

        result = execute_capability(
            "project.update",
            keyed({"name": "Renamed"}),
            principal=self.principal,
            target=project.slug,
            expected_updated_at=project.updated_at.isoformat(),
        )

        self.assertTrue(result["ok"], result)
        self.assertEqual(Project.objects.get(pk=project.pk).name, "Renamed")


ROOT = Path(__file__).resolve().parents[4]
# A module that builds sentences every way HQ does, and refuses text every way
# it could arrive, and each count whose words a rule cannot pluralize; each line
# mypy must refuse ends in "# refused".
REFUSING = """
from dataclasses import dataclass, replace
from typing import Final

from hq.platform.application.record_errors import InputError, PolicyError, Sentence, worded
from hq.platform.application.record_errors import PolicyError as Renamed
from hq.platform.application.display_words import Code
from hq.platform.application.labels import say
from hq.platform.application.ui import agreed, counted, ended
from hq.platform.application.card_items import Counted
from hq.platform.application.page_parts import SectionPart

OFF: Final = "It is switched off."


@dataclass(frozen=True)
class Command:
    name: str
    days: int
    parts: tuple[str, ...]


@dataclass(frozen=True)
class Held:
    missing: Sentence


def refuse(why: Sentence) -> None:
    raise PolicyError(why)


def because() -> Sentence:
    return worded(OFF)


def told(command: Command) -> Sentence:
    return command.name  # refused


class Wordy(PolicyError):  # refused
    def __init__(self, reason: Sentence) -> None:
        super().__init__(reason)


def handle(command: Command, flag: bool, untyped) -> None:  # type: ignore[no-untyped-def]
    reason = worded(OFF if flag else "Not now.")
    refuse("Refused.")
    Held("That record was not found.")
    PolicyError(f"{counted(command.days, 'day')} left, {because()} {reason.lower()}")
    PolicyError(str(command))  # refused
    InputError(f"{command.name} is taken.")  # refused
    InputError(untyped.name)  # refused
    refuse(command.name)  # refused
    Held(command.name)  # refused
    replace(Held("Gone."), missing=command.name)  # refused
    Renamed(ended(f"Taken by {command.name}"))  # refused
    PolicyError(f"{counted(1, command.name)} left.")  # refused
    PolicyError(*command.parts)  # refused
    PolicyError(say(t"{counted(command.days, 'day')} left{t' for now' if flag else ''}."))
    PolicyError(say(t"{Code(command.name)} is taken."))  # refused
    say(t"{Code(command.name)} is taken{t', {counted(command.days, 'day')} ago' if flag else ''}.")
    say(t"{command.name} is taken.")  # refused
    say(t"Taken by {OFF if flag else Code(command.name)}{t' as {command.name}' if flag else ''}.")  # refused
    template = t"Taken."
    say(template)  # refused
    say(t"{Code(command.name)} to {Code(command.name)}")
    f"Runs {Code(command.name)} as {Code(command.name)}"
    f"{Code(command.name)} to {Code(command.name)}"  # refused
    Code(command.name) + " admitted"  # refused
    counted(command.days, "key set")  # refused
    counted(command.days, f"{command.name} record")  # refused
    counted(command.days, command.name)  # refused
    agreed(command.days, "it" if flag else command.name)  # refused
    counted(command.days, "key" if flag else "secret")
    counted(command.days, command.name, f"{command.name}s")
    Counted(command.days, "draft")
    Counted(command.days, command.name)  # refused
    SectionPart(heading="Keys", counts=command.parts, noun="key set")  # refused
    SectionPart(heading="Keys", counts=command.parts, noun="key set", nouns="key sets")
"""


@tag("source")
class SentenceTypeTests(SimpleTestCase):
    """mypy, through tools/lint/mypy_sentence.py, refuses every way text HQ did not write could reach a refusal,
    and every count of words given without the plural a rule cannot spell."""

    def test_mypy_refuses_each_line_that_carries_text_hq_did_not_write(self):
        from mypy import api

        with tempfile.TemporaryDirectory() as scratch:
            module = Path(scratch, "refusing.py")
            module.write_text(REFUSING)
            held = ["--enable-error-code", "return-value", "--enable-error-code", "assignment"]
            config = ["--config-file", str(ROOT / "tools/lint/mypy-reach.toml"), "--cache-dir", scratch]
            out, _, _ = api.run([*config, *held, "--no-error-summary", str(module)])

        lines = REFUSING.splitlines()
        reported = {int(found) for found in re.findall(r"refusing\.py:(\d+): error", out)}
        refused = {number for number, line in enumerate(lines, 1) if line.endswith("# refused")}
        self.assertEqual(reported, refused, out)
