"""A capability call's envelope is read by the schema the document publishes for it,
before any capability runs."""

from django.test import SimpleTestCase
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from hq.platform.application.call_envelope import ENVELOPE
from hq.platform.application.integration_specs import TARGET_KINDS

from .. import views


def _held(target, kind) -> bool:
    try:
        ENVELOPE.validate_python({"target": target}, context={"target_kind": kind})
    except ValidationError:
        return False
    return True


class CallEnvelopeTests(SimpleTestCase):
    def test_a_target_is_held_to_exactly_what_its_kind_says(self):
        sent = ("", "7", "07", "example-phone", "two words", "https://agent.example.com/client.json")
        for kind in TARGET_KINDS:
            schema = views.request_schema({"input_schema": {"type": "object"}, "target": kind})
            for target in (*sent, *((7,) if kind == "integer" else ())):
                with self.subTest(kind=kind, target=target):
                    said = Draft202012Validator(schema).is_valid({"target": target})
                    self.assertEqual(said, _held(target, kind))

    def test_a_client_id_the_provider_could_not_have_registered_is_refused(self):
        for target in ("https://agent.example.com/client.json", "two words"):
            with self.subTest(target=target):
                self.assertFalse(_held(target, "client_id"))

    def test_a_time_as_written_reaches_the_capability(self):
        written = "2026-11-02T14:30:00.123456+00:00"
        self.assertEqual(ENVELOPE.validate_python({"expected_updated_at": written})["expected_updated_at"], written)
