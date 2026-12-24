"""Schema-to-form projection tests; canonical validation remains authoritative."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated

from django.http import QueryDict
from django.test import SimpleTestCase
from pydantic import Field, TypeAdapter, ValidationError

from hq.platform.application.capabilities import validate_command
from hq.platform.application.command_fields import Day, ForAgents
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.integration_specs import CapabilitySpec
from hq.platform.application.web_writes import form_payload


class CapabilityCommandFormTests(SimpleTestCase):
    def test_a_field_for_agents_is_left_off_the_form_and_one_it_must_be_sent_is_refused(self):
        @dataclass(frozen=True, slots=True)
        class ExampleCommand:
            note: str = ""
            trace: Annotated[str, ForAgents()] = ""

        @dataclass(frozen=True, slots=True)
        class ExampleAsked:
            trace: Annotated[str, ForAgents()]

        def spec(command):
            return CapabilitySpec(
                "example.check.run", "Check it.", "remote_write", "example.write", command, lambda command: {}
            )

        self.assertEqual(set(command_form_class(spec(ExampleCommand)).payload_schema), {"note"})
        with self.assertRaises(ValueError):
            command_form_class(spec(ExampleAsked))

    def test_a_list_of_decimals_is_written_a_number_to_a_row(self):
        # A named type, as a command declares a value it holds in several fields.
        type Gpa = Annotated[Decimal, Field(ge=0, le=4, decimal_places=2)]

        @dataclass(frozen=True, slots=True)
        class ExampleTargets:
            targets: tuple[Gpa, ...] = ()

        spec = CapabilitySpec(
            "example.targets.set", "", "remote_write", "example.write", ExampleTargets, lambda command: {}
        )
        form = command_form_class(spec, fields=("targets",))(QueryDict("targets=3.50&targets=3.75"))

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(validate_command(spec, form_payload(form, spec)).targets, (Decimal("3.50"), Decimal("3.75")))


class DayTests(SimpleTestCase):
    def test_a_day_is_the_iso_date_its_schema_says_and_nothing_pydantic_would_read_as_one(self):
        days = TypeAdapter(Day | None)

        self.assertEqual(days.json_schema()["anyOf"][0], {"format": "date", "type": "string"})
        for sent, taken in (("2026-11-18", date(2026, 11, 18)), (date(2026, 11, 18), date(2026, 11, 18)), (None, None)):
            with self.subTest(sent=sent):
                self.assertEqual(days.validate_python(sent), taken)
        for sent in (0, 1_700_000_000, 0.0, "0", "1700000000", "20261118", " 2026-11-18", "2026-11-18\n", True):
            with self.subTest(sent=sent), self.assertRaises(ValidationError):
                days.validate_python(sent)
