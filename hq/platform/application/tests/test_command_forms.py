"""Schema-to-form projection tests; canonical validation remains authoritative."""

from dataclasses import dataclass

from django.test import SimpleTestCase

from hq.platform.application.command_forms import command_form_class


class CapabilityCommandFormTests(SimpleTestCase):
    def test_a_field_for_agents_is_left_off_the_form_and_one_it_must_be_sent_is_refused(self):
        from typing import Annotated

        from hq.platform.application.command_fields import ForAgents
        from hq.platform.application.integration_specs import CapabilitySpec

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

        self.assertEqual(set(command_form_class(spec(ExampleCommand)).payload_names), {"note"})
        with self.assertRaises(ValueError):
            command_form_class(spec(ExampleAsked))

    def test_a_list_of_decimals_is_written_a_number_to_a_row(self):
        from decimal import Decimal
        from typing import Annotated

        from django.http import QueryDict
        from pydantic import Field

        from hq.platform.application.capabilities import validate_command
        from hq.platform.application.integration_specs import CapabilitySpec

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
        self.assertEqual(validate_command(spec, form.command_payload).targets, (Decimal("3.50"), Decimal("3.75")))
