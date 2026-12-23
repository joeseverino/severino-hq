"""What the controller is handed: the whole spec, from one owner, by every provider alike."""

import json
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, tag
from pydantic import TypeAdapter

from hq.platform.application import provider_forms, zones
from hq.platform.application.entity_links import record_name
from hq.platform.application.infrastructure import (
    ManagedResourceCommand,
    controller_contract,
    delivery_targets,
    managed,
    resolved_spec,
    save_managed_resource,
)
from hq.platform.application.inventory import service_hostnames
from hq.platform.application.resource_operations import OperationCommand, request_removal
from hq.platform.application.security import cli_principal
from hq.platform.application.tests.consent import consented
from hq.platform.core.testing import declare, managing_everything

from ..connection_kinds import CONNECTION_KINDS
from ..credential_reads import observer_permissions
from ..desired_state import advance_dependents
from ..models import ManagedResource
from ..provider_adapters import INBOUND
from ..providers import PROVIDERS
from .certificate_cases import certificate_spec, declare_targets


class ControllerContractTests(TestCase):
    def test_a_spec_stored_before_a_field_existed_reaches_the_controller_whole(self):
        """The controller indexes a spec's fields, so a missing one is a crash
        mid-reconcile."""

        resource = ManagedResource.objects.create(
            key="legacy-proxy",
            kind="npm.proxy_host",
            spec={
                "domain_names": ["app.example.com"],
                "forward_scheme": "http",
                "forward_host": "192.0.2.10",
                "forward_port": 8000,
            },
        )

        spec = controller_contract(resource)["resource"]["spec"]

        self.assertLessEqual(set(PROVIDERS["npm.proxy_host"].spec_type.model_fields), set(spec))


class ResolvedCertificateTests(TestCase):
    def setUp(self):
        managing_everything()
        self.targets = declare_targets()
        self.certificate = declare("example-wildcard", "tls.certificate", certificate_spec())

    def test_each_target_supplies_the_settings_its_certificate_does_not(self):
        # Two certificates at one target must not collide on one name there.
        other = declare(
            "another", "tls.certificate", {**certificate_spec(), "certificate_name": "another", "install_on": ["edge"]}
        )
        consumers = {item["connection_ref"]: item for item in resolved_spec(self.certificate)["consumers"]}

        for target in self.targets:
            consumer = consumers.pop(target.spec["connection_ref"])
            with self.subTest(consumer["kind"]):
                self.assertEqual(consumer | target.spec, target.spec)
        self.assertEqual(consumers, {})
        self.assertEqual(resolved_spec(other)["consumers"][0]["name"], "another-caddy")

        ManagedResource.objects.filter(kind="tls.delivery_target").delete()
        self.assertNotIn("consumers", resolved_spec(self.certificate))

    def test_a_shared_host_installs_only_names_the_certificate_covers(self):
        spec = resolved_spec(self.certificate)
        resolved = TypeAdapter(PROVIDERS["tls.certificate"].resolved_type)
        (cpanel,) = (item for item in spec["consumers"] if item["kind"] == "cpanel")
        cpanel["install_domains"] = ["quiz.example.net"]
        resolved.validate_python(spec)

        cpanel["install_domains"] = ["not-covered.example"]
        with self.assertRaisesRegex(ValueError, "cpanel_names_covered"):
            resolved.validate_python(spec)

    def test_a_certificate_has_new_work_exactly_when_what_it_resolves_to_moves(self):
        """Its own spec is byte-identical through each of these. The first
        fingerprint queues nothing, or every resource would look changed at
        once."""

        consent = consented(cli_principal())

        def settle():
            advance_dependents(delivery_targets())

        def edit():
            target = managed().record("example-npm-certificate-target")
            target.spec = {**target.spec, "discover_covered_hosts": True}
            target.save(update_fields=["spec"])
            settle()

        def save():
            edge = managed().record("edge-certificate-target")
            spec = {**edge.spec, "certificate_directory": "/srv/certs"}
            command = ManagedResourceCommand(key=edge.key, kind=edge.kind, spec=spec)
            save_managed_resource(command, consented=consent, current=edge)

        def remove():
            request_removal(OperationCommand(), consented=consent, current=managed().record("edge-certificate-target"))

        for change, moves in ((settle, 0), (settle, 0), (edit, 1), (save, 1), (remove, 1)):
            with self.subTest(change=change.__name__):
                before = self.certificate.generation
                change()
                self.certificate.refresh_from_db()
                self.assertEqual(self.certificate.generation, before + moves)


class EveryProviderTests(SimpleTestCase):
    def test_what_a_provider_answers_of_one_question_it_answers_whole(self):
        """Half an answer makes a page report HQ's own silence as a fact."""

        for kind, provider in PROVIDERS.items():
            with self.subTest(kind):
                # The address a name resolves to is where that name is served.
                self.assertFalse(provider.answers and not provider.origin, "no origin for the names it answers")
                self.assertFalse(
                    provider.facet and provider.covers and not provider.hostnames, "no names for what it covers"
                )
                # A form prints a change's effect under the field it names.
                fields = provider.schema().get("properties", {})
                for name, effect in provider.change_effects:
                    described = fields.get(name, {}).get("description", "")
                    self.assertFalse(
                        effect in described or (described and described in effect), f"{name} says its effect twice"
                    )

    @tag("source")
    def test_every_permission_hq_asks_github_for_is_one_its_app_is_registered_with(self):
        """GitHub refuses a token asking for more than the App declares."""

        apps = json.loads((Path(settings.BASE_DIR) / "deploy/github-apps.json").read_text())["apps"]
        declared, levels = apps["hq"]["permissions"], ("read", "write")
        provider = "github_app"
        for name in (
            *observer_permissions(provider),
            *CONNECTION_KINDS[provider].writes,
            *INBOUND[provider].requires,
        ):
            with self.subTest(name=name):
                key, level = name.api.split(": ")
                self.assertGreaterEqual(levels.index(declared[key]), levels.index(level))


class FailingHookTests(SimpleTestCase):
    """What a provider's hook cannot answer is logged and the rest still stands."""

    def test_a_spec_a_hook_cannot_read_reads_as_nothing(self):
        # A rewrite without the domain its hostnames hook reads.
        unreadable = {"answer": "192.0.2.11", "enabled": True}
        for read, answer in (
            (lambda: service_hostnames("adguard.rewrite", unreadable), ()),
            (lambda: record_name("adguard.rewrite", unreadable, "rewrite-key"), "rewrite-key"),
        ):
            with self.subTest(answer), self.assertLogs("severino.providers", "WARNING") as logged:
                self.assertEqual(read(), answer)
            self.assertEqual([record.event for record in logged.records], ["providers.spec.unreadable"])

    def test_a_forms_live_lookup_offers_nothing(self):
        provider = mock.Mock(kind="example.kind", choices="example:choices")
        with (
            mock.patch.object(provider_forms, "import_reference", return_value=mock.Mock(side_effect=RuntimeError)),
            self.assertLogs("severino.providers", "ERROR") as logged,
        ):
            self.assertEqual(provider_forms._live(provider, provider.choices, None), {})

        self.assertIn("example.kind", logged.output[0])

    def test_a_zones_card_leaves_the_other_cards(self):
        found = {"example:failing": mock.Mock(side_effect=RuntimeError), "example:answering": lambda zone: "a card"}
        with (
            mock.patch.object(zones, "ZONE_INSIGHTS", tuple(found)),
            mock.patch.object(zones.plugins, "import_reference", found.__getitem__),
            self.assertLogs("severino.zones", "ERROR") as logged,
        ):
            self.assertEqual(zones.Zone("example.com").insights, ("a card",))

        self.assertIn("example:failing", logged.output[0])
