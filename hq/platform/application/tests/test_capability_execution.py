"""How a capability runs: what may be declared, what it takes, and what its retry key keeps."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase
from pydantic import AfterValidator, ValidationError, create_model, field_validator

from hq.domains.control_plane.models import CapabilityRule, OperationRequest
from hq.domains.projects.models import Project
from hq.platform.application.dependency_updates import DEPENDENCY_UPDATES
from hq.platform.core.testing import connection, declare

from ..capabilities import command_spec, describe_capabilities, execute_capability, validate_command
from ..contracts import Closed
from ..integration_specs import IDEMPOTENCY_FIELD, command_adapter
from ..integration_validation import validate_capability_spec
from ..security import Capability, Principal, cli_principal


class Opaque:
    pass


@dataclass(frozen=True)
class Unschemable:
    held: Opaque


@dataclass(frozen=True, slots=True)
class Wordy:
    token: Annotated[str, AfterValidator(str.strip)]


@dataclass(frozen=True)
class Keyed:
    idempotency_key: str = ""


class KeyedDict(TypedDict, total=False):
    idempotency_key: str


def _token(cls, value):
    return value


def _wordy_model() -> object:
    validators = {"_token": field_validator("token")(_token)}
    return create_model("WordyModel", __base__=Closed, __validators__=validators, token=str)


class DeclarationTests(SimpleTestCase):
    def test_a_command_declared_past_what_the_runner_keeps_does_not_load(self):
        create, update = command_spec("project.create"), command_spec("project.update")
        refused: dict[str, tuple[type[Exception], str, Callable[[], object]]] = {
            "a padded label": (
                ImproperlyConfigured,
                "",
                lambda: validate_capability_spec(replace(create, label=" Create a project")),
            ),
            "a type with no schema": (
                ImproperlyConfigured,
                "cannot emit JSON Schema",
                lambda: validate_capability_spec(replace(create, command_type=Unschemable)),
            ),
            # The runner keeps the retry key: no command answers a retry a second way.
            "a key of its own": (TypeError, IDEMPOTENCY_FIELD, lambda: replace(create, command_type=Keyed)),
            "a typed dict's key": (TypeError, IDEMPOTENCY_FIELD, lambda: replace(create, command_type=KeyedDict)),
            "a kept write with no listing of its targets": (
                TypeError,
                "declare its Target's resource",
                lambda: replace(update, target=replace(update.target, resource=None), subject_resource=None),
            ),
            # A refusal's words are HQ's, never a validator's.
            "a wordy validator": (TypeError, "", lambda: command_adapter(Wordy)),
            "a wordy model": (TypeError, "", _wordy_model),
        }
        for name, (error, said, declared) in refused.items():
            with self.subTest(name), self.assertRaisesRegex(error, said):
                declared()

    def test_a_payload_is_held_to_the_json_types_its_schema_publishes(self):
        """A whole number sent as ``2.0`` is the integer JSON Schema calls it;
        a fraction, a numeral's text or a boolean is no integer."""

        spec = command_spec("app_update.approve")
        sent = {"repository": "example/alpha", "head_sha": "f" * 40}

        self.assertEqual(validate_command(spec, {**sent, "number": 7.0}).number, 7)
        for number in (7.5, "7", True):
            with self.subTest(number=number), self.assertRaises(ValidationError):
                validate_command(spec, {**sent, "number": number})


class RetryKeyTests(TestCase):
    """One retry convention for every capability that changes something: a call refused or held keeps nothing."""

    AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ, "write_projects"}))

    def test_every_capability_that_is_not_a_read_publishes_the_key_and_none_requires_it(self):
        """Read from the catalog a caller is handed, so it holds what an agent sends."""

        for item in describe_capabilities(principal=cli_principal())["capabilities"]:
            schema = item["input_schema"]
            with self.subTest(capability=item["name"]):
                self.assertEqual(IDEMPOTENCY_FIELD in schema.get("properties", {}), item["effect"] != "read")
                self.assertNotIn(IDEMPOTENCY_FIELD, schema.get("required", ()))

    def test_the_same_key_runs_once_a_refusing_or_holding_rule_is_lifted(self):
        for rule, answered in (("deny", "denied_by_policy"), ("approve", "awaiting_approval")):
            payload = {"name": "Example", "slug": rule, IDEMPOTENCY_FIELD: f"create-{rule}"}
            ruled = CapabilityRule.objects.filter(subject=self.AGENT.actor, capability="project.create")
            with self.subTest(rule=rule):
                CapabilityRule.objects.create(subject=self.AGENT.actor, capability="project.create", rule=rule)
                answer = execute_capability("project.create", payload, principal=self.AGENT)
                self.assertEqual(answer.get("status") or answer["error"]["code"], answered)
                self.assertFalse(Project.objects.filter(slug=rule).exists())
                ruled.delete()

                self.assertNotIn("status", execute_capability("project.create", payload, principal=self.AGENT))
                self.assertTrue(Project.objects.filter(slug=rule).exists())

    def test_a_handlers_own_refusal_keeps_nothing_under_its_key(self):
        project = Project.objects.create(name="Example", slug="example", dependency_updates=True)
        payload = {"dependency_updates": False, IDEMPOTENCY_FIELD: "switch-once"}

        def switch():
            return execute_capability(DEPENDENCY_UPDATES, payload, principal=cli_principal(), target="example")

        self.assertEqual(switch()["error"]["code"], "precondition")
        project.repository_url = "https://github.com/example/example"
        project.save()

        self.assertTrue(switch()["ok"])


class ScheduledTests(TestCase):
    def test_the_scheduler_leaves_a_record_its_connection_only_reads_alone(self):
        from ..controller import schedule_automatic_operations

        resource = declare(
            "app-rewrite",
            "adguard.rewrite",
            {"domain": "app.example.com", "answer": "10.0.0.10"},
            enabled=True,
            generation=2,
            observed_generation=1,
        )
        held = connection("adguard", manages=False)
        scheduled = OperationRequest.objects.filter(resource=resource)
        schedule_automatic_operations("example-controller")
        self.assertFalse(scheduled.exists())

        held.manages = True
        held.save()
        schedule_automatic_operations("example-controller")
        self.assertTrue(scheduled.exists(), "the same record is applied once its connection manages")
