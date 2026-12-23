"""Both sides of the controller bridge keep the contract it emits, whatever the action.

The Go controller's types and client are generated from the contract, so a
payload it can send is one its schemas take, and an answer it can read is one
they describe. These walk every action: the payloads against the emitted JSON
Schema, the answers against each action's type.
"""

import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings
from jsonschema import Draft202012Validator, FormatChecker

from hq.domains.control_plane.bridge_actions import DECLARED
from hq.domains.control_plane.bridge_contract import contract
from hq.domains.control_plane.models import DashboardConfiguration, DashboardRefreshRequest, OperationRequest
from hq.platform.application.certificates import UploadCertificateCommand, store_certificate
from hq.platform.application.glance import panel_specs
from hq.platform.application.infrastructure import managed
from hq.platform.application.report_testing import certificate_served
from hq.platform.application.resource_operations import OperationCommand, request_certificate_renewal
from hq.platform.application.security import cli_principal
from hq.platform.application.tests.consent import consented
from hq.platform.application.tests.test_certificates import SEAL_PUBLIC_KEY, a_certificate
from hq.platform.core.testing import declare, managing_everything

from . import bridge_client
from .bridge_client import EXAMPLES
from .certificate_cases import certificate_spec, declare_targets

CONTRACT = contract()
FORMATS = FormatChecker(("date",))
FORMATS.checks("date-time", ValueError)(lambda value: not isinstance(value, str) or bool(datetime.fromisoformat(value)))
MARKER = "a-value-nobody-should-echo"
# A value of every JSON type, and those a lenient reader takes for another.
ODD: tuple[Any, ...] = (
    None,
    True,
    "true",
    7,
    "7",
    -1,
    0.5,
    MARKER,
    MARKER * 200,
    [],
    [MARKER],
    {},
    {"example_unknown": MARKER},
)


def departures(value: Any) -> Iterator[Any]:
    """``value`` with one node changed: replaced by each odd value, a member left out, or one added."""

    yield from ODD
    if isinstance(value, dict):
        yield {**value, "example_unknown": MARKER}
        for key, child in value.items():
            yield {other: kept for other, kept in value.items() if other != key}
            yield from ({**value, key: changed} for changed in departures(child))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from ([*value[:index], changed, *value[index + 1 :]] for changed in departures(child))


class PayloadTests(TestCase):
    def test_an_action_runs_on_exactly_the_payloads_its_contract_takes(self):
        self.assertEqual(set(EXAMPLES), {name for name, action in DECLARED.items() if action.body is not None})
        for action, example in EXAMPLES.items():
            body = CONTRACT["paths"][f"/{action}"]["post"]["requestBody"]["content"]["application/json"]["schema"]
            schema = {**body, "components": CONTRACT["components"]}
            takes, conforms = (Draft202012Validator(schema, format_checker=checked) for checked in (None, FORMATS))
            self.assertTrue(conforms.is_valid(example), action)
            departing = []
            for payload in (example, *departures(example)):
                refusal = DECLARED[action].refusal(payload)
                with self.subTest(action=action, payload=json.dumps(payload)[:300]):
                    if refusal is None:
                        # A moment or a day no reader can parse may still be taken, as one nobody read.
                        self.assertTrue(takes.is_valid(payload))
                    else:
                        self.assertFalse(conforms.is_valid(payload), refusal)
                        self.assertNotIn(MARKER, refusal)
                        departing.append((payload, refusal))
            ran: list[tuple[str, Any]] = []
            app = bridge_client.recording(ran)
            payload, refusal = departing[-1]
            answer = bridge_client.send(action, payload, app)
            self.assertEqual((answer.status, answer.media_type), (422, "application/problem+json"))
            self.assertEqual((answer.json()["detail"], ran), (refusal, []))
            self.assertEqual(bridge_client.send(action, example, app).status, 200)
            self.assertEqual([name for name, _ in ran], [action])


@override_settings(SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY)
class AnswerTests(TestCase):
    """Each call goes through ``bridge_client.call``, which holds the answer to the action's own type."""

    def test_every_action_answers_as_its_contract_says(self):
        managing_everything()
        DashboardConfiguration.objects.create(weather_point=EXAMPLES["glance"][0]["weather"]["point"])
        DashboardRefreshRequest.objects.create(panel_id="weather")
        declare_targets()
        certificate = declare("example-wildcard", "tls.certificate", certificate_spec())
        declare("example-uploaded", "tls.uploaded_certificate", {"certificate_name": "example", "install_on": ["edge"]})
        fullchain, private_key = a_certificate("app.example.com")
        store_certificate(
            UploadCertificateCommand(fullchain=fullchain, private_key=private_key),
            principal=cli_principal(),
            current=managed().record("example-uploaded"),
        )
        OperationRequest.objects.all().delete()
        renewal = {"capability": ["tls.certificate:renew"]}
        self.assertIsNone(bridge_client.call("peek", **renewal)["operation"])
        self.assertIsNone(bridge_client.call("claim", controller_id="example", **renewal)["operation"])
        request_certificate_renewal(OperationCommand(), consented=consented(cli_principal()), current=certificate)

        asked: dict[str, dict[str, Any]] = {
            "peek": renewal,
            "claim": {"controller_id": "example", **renewal},
            "export": {"resource": certificate.key},
            "material": {"resource": "example-uploaded"},
            "job": {"name": "sessions.clear"},
            "waiting": {"app": bridge_client.worker(), "profile": ["example.change"]},
            "events": {"app": bridge_client.events()},
        }
        # A lease held for work that is no run, and what a certificate's apply reads back.
        payloads = {**EXAMPLES, "renew": {}, "report": {**EXAMPLES["report"], "status": certificate_served()}}
        answers: dict[str, Any] = {}
        # Work is claimed before it is renewed or reported.
        first = ("peek", "claim", "renew")
        for action in (*first, *sorted(set(DECLARED) - set(first))):
            takes = DECLARED[action].query.parameters()
            query = asked.get(action, {"controller_id": "example"} if "controller-id" in takes else {})
            if "operation" in takes:
                query = {**query, "operation": answers["claim"]["operation"]["id"]}
            with self.subTest(action=action):
                answers[action] = bridge_client.call(action, payloads.get(action), **query)
        for held in ("peek", "claim"):
            self.assertIn("verification", answers[held], "a certificate's work carries how it is verified")
        self.assertIn("age_seconds", answers["sweep-due"], "the sweep above it is the last")

    def test_the_contract_names_every_glance_panel(self):
        # The weather panel is declared only once a point is configured.
        configuration = DashboardConfiguration(weather_point="40.0,-75.0")
        self.assertEqual(
            set(CONTRACT["components"]["schemas"]["GlancePanelID"]["enum"]),
            {spec.id for spec in panel_specs(configuration)},
        )

    def test_the_registry_names_the_extensions_the_image_composes(self):
        source = {
            "plugin": "example",
            "source_repository": "example/ext",
            "source_workflow": ".github/workflows/admit.yml",
            "source_commit": "0" * 40,
        }
        with patch("hq.platform.application.controller.admitted_sources", return_value=(source,)):
            self.assertEqual(bridge_client.call("registry")["extensions"], [source])
