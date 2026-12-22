"""How a capability runs: who may call it, what it checks, and what it records."""

from dataclasses import dataclass
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase


class PayloadTypeTests(SimpleTestCase):
    def test_a_payload_is_held_to_the_json_types_its_schema_publishes(self):
        """A whole number sent as ``2.0`` is the integer JSON Schema calls it;
        a fraction, a numeral's text or a boolean is no integer."""

        from pydantic import ValidationError

        from ..capabilities import command_spec, validate_command

        spec = command_spec("app_update.approve")
        sent = {"repository": "example/alpha", "head_sha": "f" * 40}

        self.assertEqual(validate_command(spec, {**sent, "number": 7.0}).number, 7)
        for number in (7.5, "7", True):
            with self.subTest(number=number), self.assertRaises(ValidationError):
                validate_command(spec, {**sent, "number": number})


class KeptDeclarationTests(SimpleTestCase):
    def test_a_targeted_kept_write_without_the_resource_listing_its_targets_does_not_declare(self):
        from dataclasses import replace

        from ..capabilities import command_spec

        with self.assertRaisesMessage(TypeError, "declare its Target's resource"):
            update = command_spec("project.update")
            replace(update, target=replace(update.target, resource=None), subject_resource=None)


class CapabilityTests(TestCase):
    def test_a_validator_that_refuses_in_words_of_its_own_does_not_load(self):
        from typing import Annotated

        from pydantic import AfterValidator, create_model, field_validator

        from ..contracts import Closed
        from ..integration_specs import command_adapter

        @dataclass(frozen=True, slots=True)
        class WordyCommand:
            token: Annotated[str, AfterValidator(str.strip)]

        with self.assertRaises(TypeError):
            command_adapter(WordyCommand)

        def _token(cls, value):
            return value

        with self.assertRaises(TypeError):
            create_model(
                "WordyModel", __base__=Closed, __validators__={"_token": field_validator("token")(_token)}, token=str
            )

    def test_the_operator_call_refuses_a_malformed_request(self):
        from django.core.management.base import CommandError

        for raw in (
            "not json",
            "[]",
            '{"tool": 3}',
            '{"tool": "no_such_tool"}',
            '{"tool": "describe_resources", "arguments": []}',
        ):
            with (
                self.subTest(raw=raw),
                mock.patch("sys.stdin", StringIO(raw)),
                self.assertRaises(CommandError),
            ):
                call_command("hq_call", stdout=StringIO())
