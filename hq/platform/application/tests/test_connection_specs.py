"""Contract tests for HQ's shared connection registry."""

from dataclasses import replace
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.urls import reverse

from hq.platform.application.command_routes import runs_at
from hq.platform.application.markup_testing import text
from hq.platform.core.testing import NOBODY, OPERATOR, READER, SignedInTestCase, connection

from ..command_center import command_center
from ..connections.catalog import connection_catalog
from ..connections.reachable import (
    ConnectionAbility,
    ConnectionFact,
    ConnectionInstance,
    ConnectionLink,
    ConnectionSpec,
)
from ..field_masks import WHOLE_RECORD
from ..integrations import held_graph
from ..plugin_testing import offering
from ..resources import list_resource
from ..security import Capability, Principal
from .host_only import host_only
from .sentinel import SENTINEL

FINANCE = Principal("finance", "test", frozenset({"example.finance.read"}))
FINANCE_OPERATOR = Principal(
    "finance-operator",
    "test",
    frozenset({"example.finance.read", "write_projects"}),
)
# The finance reader, admitted to the registered connections read.
FINANCE_READER = Principal("finance-reader", "test", frozenset({Capability.READ, "example.finance.read"}))
INFRA_OPERATOR = Principal(
    "infrastructure-operator",
    "test",
    frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}),
)


def _finance_spec() -> ConnectionSpec:
    abilities = (
        ConnectionAbility(
            "accounts.read",
            "Read accounts",
            "Read account identity and balances.",
            required_scopes=("accounts:read",),
        ),
        ConnectionAbility(
            "transactions.sync",
            "Sync transactions",
            "Refresh transaction history.",
            effect="remote_write",
            required_scopes=("transactions:read",),
        ),
    )
    instance = ConnectionInstance(
        "capital-one",
        "Capital One",
        "aggregator",
        "good",
        "healthy",
        granted_scopes=("accounts:read",),
        scopes_known=True,
        ability_names=("accounts.read", "transactions.sync"),
        targets=(ConnectionLink("4 accounts", "/example/accounts/"),),
        facts=(ConnectionFact("Last refresh", "12 hours ago"),),
        credential_model="scoped",
    )
    return ConnectionSpec(
        "example.finance",
        "Financial institutions",
        "Linked institutions and their granted access.",
        "example.finance.read",
        lambda: (instance,),
        abilities,
        setup_route="dashboard",
        management_route="dashboard",
        secret_store="Example Vault",
    )


def _standing(principal: Principal) -> list[dict]:
    """Each connection as the registered ``connections`` read answers it."""

    return list_resource("connections", principal=principal, fields=[WHOLE_RECORD])["items"]


class ConnectionExecutionTests(TestCase):
    def test_the_first_steps_ask_no_extension_for_its_connections_once_one_was_added(self):
        from .. import getting_started
        from ..projection import projection_scope

        connection("cloudflare")
        spec = _finance_spec()
        provider = mock.Mock(side_effect=spec.instance_provider)
        with offering(replace(spec, instance_provider=provider)), projection_scope():
            steps = {step.id: step.done for step in getting_started.steps(FINANCE_READER)}

        self.assertTrue(steps["connection"])
        provider.assert_not_called()

    def test_the_first_steps_only_count_connections_visible_to_each_principal(self):
        from .. import getting_started
        from ..projection import projection_scope

        spec = _finance_spec()
        provider = mock.Mock(side_effect=spec.instance_provider)
        with offering(replace(spec, instance_provider=provider)), projection_scope():
            for principal, expected in ((NOBODY, False), (FINANCE_READER, True), (NOBODY, False)):
                with self.subTest(principal.actor):
                    provider.reset_mock()
                    steps = {step.id: step.done for step in getting_started.steps(principal)}
                    self.assertEqual(steps["connection"], expected)
                    if not expected:
                        provider.assert_not_called()

    def test_a_command_link_requires_scope_evidence_and_hq_authority(self):
        base = _finance_spec()
        ability = replace(base.abilities[0], capability="project.create")
        instance = replace(
            base.instance_provider()[0],
            ability_names=(ability.name,),
        )
        spec = replace(
            base,
            abilities=(ability,),
            instance_provider=lambda: (instance,),
        )
        with offering(spec):
            reader = connection_catalog(principal=FINANCE)[0].connections[0]
            operator = connection_catalog(principal=FINANCE_OPERATOR)[0].connections[0]

        self.assertIsNone(reader.abilities[0].action)
        action = operator.abilities[0].action
        self.assertIsNotNone(action)
        self.assertEqual(action.capability, "project.create")
        # Addressed where a page's control for the command is: the route whose view runs it.
        self.assertEqual(runs_at(action.url), "project.create")

    def test_a_command_about_another_resources_records_is_never_aimed_at_the_connection(self):
        # A project command offered beside a bank connection: the bank's id is
        # no project's slug, so the link opens the form that chooses one.
        # (A command about the connection itself: test_refused_links.)
        base = _finance_spec()
        # Neither the ability nor the instance says what proves it, so HQ's own grant alone offers it.
        ability = replace(base.abilities[0], capability="project.update", required_scopes=())
        instance = replace(
            base.instance_provider()[0], ability_names=(ability.name,), scopes_known=False, credential_model="unknown"
        )
        spec = replace(base, abilities=(ability,), instance_provider=lambda: (instance,))
        with offering(spec):
            action = connection_catalog(principal=FINANCE_OPERATOR)[0].connections[0].abilities[0].action

        self.assertEqual(action.target, "")
        self.assertNotIn(instance.id, action.url)

    def test_machine_catalog_emits_the_same_safe_actions_as_the_web_projection(self):
        with offering(_finance_spec()):
            instance = next(item for item in _standing(FINANCE_READER) if item["family"] == "example.finance")

        self.assertEqual(
            [action["name"] for action in instance["actions"]],
            ["open", "manage", "relationships"],
        )
        self.assertTrue(next(action["recommended"] for action in instance["actions"] if action["name"] == "manage"))


class ConnectionRegistrationTests(TestCase):
    def test_command_center_finds_the_live_instance_not_only_its_family(self):
        spec = _finance_spec()
        with offering(spec):
            discovered = command_center("capital", principal=FINANCE, live=True)

        self.assertEqual(discovered["connections"][0].label, "Capital One")

    def test_two_letter_query_matches_word_starts_not_word_middles(self):
        with host_only():
            discovered = command_center("sp", principal=READER)

        self.assertNotIn(
            "infrastructure.resource.create",
            {item.name for item in discovered["commands"]},
        )

    def test_command_center_finds_a_connection_by_the_abilities_its_terms_match(self):
        for query, matched in (
            ("tailscale", {"Tailnet device", "Tailnet policy"}),
            ("tailnet proxy", {"Proxy host", "Tailnet device"}),
        ):
            with self.subTest(query), host_only():
                discovered = command_center(query, principal=READER)

                self.assertEqual([item.name for item in discovered["connections"]], ["infrastructure.controllers"])
                self.assertLessEqual(matched, set(discovered["connections"][0].badges))
        # A query most abilities match names a few and counts the rest.
        with host_only():
            *named, rest = command_center("e", principal=READER)["connections"][0].badges
        self.assertLessEqual(len(named), 3)
        self.assertRegex(rest, r"^\+\d+ more$")

    def test_a_command_is_found_by_its_own_words(self):
        # "tailscale" is a connection ability's word, "deploy" another's label,
        # and "changes" the effect many commands share.
        for query in ("tailscale", "deploy", "changes"):
            with self.subTest(query), host_only():
                discovered = command_center(query, principal=INFRA_OPERATOR)

                for item in discovered["commands"]:
                    words = f"{item.name} {item.label} {item.summary}".casefold()
                    self.assertIn(query, words, item.name)

    def test_a_command_runs_through_only_the_ability_that_names_it(self):
        with host_only():
            discovered = command_center("", principal=OPERATOR)

        via = {
            item.name: {badge for badge in item.badges if badge.startswith("via ")} for item in discovered["commands"]
        }
        self.assertEqual(via["lookup.name.read"], {"via Public DNS lookup"})
        # A record command runs through no connection of its own, nor does
        # one scoped to a kind that a connection governs.
        self.assertEqual(via["infrastructure.resource.update"], set())
        self.assertEqual(via["infrastructure.resource.restart"], set())

    def test_invalid_governed_resource_kinds_fail_at_composition(self):
        broken = replace(
            _finance_spec(),
            abilities=(
                replace(
                    _finance_spec().abilities[0],
                    governs_kinds=("not a dotted kind",),
                ),
            ),
        )
        with (
            offering(broken),
            self.assertRaisesRegex(ImproperlyConfigured, "invalid governed kinds"),
        ):
            held_graph()

    def test_every_malformed_instance_fails_closed_naming_what_is_wrong(self):
        good = _finance_spec().instance_provider()[0]
        cases = (
            ("non-ConnectionInstance", object()),
            ("incomplete instance", replace(good, kind=" ")),
            ("invalid granted scopes", replace(good, granted_scopes=("accounts:read", "accounts:read"))),
            ("invalid granted scopes", replace(good, refused_scopes=("accounts\nread",))),
            ("invalid relationship", replace(good, dependencies=(ConnectionLink("Box", resource_key=" box"),))),
            ("invalid relationship", replace(good, targets=(ConnectionLink(" "),))),
            ("invalid fact", replace(good, facts=(ConnectionFact("Last refresh", " "),))),
            ("unknown abilities", replace(good, ability_names=("example.missing",))),
            ("invalid relationship", replace(good, targets=(ConnectionLink("Bad", "javascript:alert(1)"),))),
            ("private URL parts", replace(good, endpoint=f"https://operator:{SENTINEL}@example.test/api")),
            ("private URL parts", replace(good, endpoint=f"https://api.example.test/link?access_token={SENTINEL}")),
            ("invalid controller id", replace(good, controller_id=" ")),
            ("keyless but reports grants", replace(good, credential_model="none")),
        )
        for refusal, emitted in cases:
            spec = replace(_finance_spec(), instance_provider=lambda emitted=emitted: (emitted,))
            with (
                self.subTest(refusal),
                offering(spec),
                self.assertRaisesRegex(ImproperlyConfigured, refusal) as refused,
            ):
                connection_catalog(principal=FINANCE)
            self.assertNotIn(SENTINEL, str(refused.exception))


class ConnectionWorkspaceTests(SignedInTestCase):
    def test_a_plugin_spec_renders_what_it_declares_without_a_host_template_change(self):
        spec = _finance_spec()
        instance = replace(spec.instance_provider()[0], kind="unclassified")
        spec = replace(spec, instance_provider=lambda: (instance,))
        with (
            offering(spec),
            mock.patch("hq.domains.control_plane.connection_views.web_principal", return_value=FINANCE),
        ):
            response = self.client.get(reverse("control_plane:connections"))

        for declared in ("Financial institutions", "Capital One", "Sync transactions", "Example Vault"):
            with self.subTest(declared):
                self.assertContains(response, declared)
        # A kind the host does not classify draws no controller prose.
        self.assertNotContains(response, "Not yet classified")

    def page_for(self, credential_model):
        spec = _finance_spec()
        instance = replace(spec.instance_provider()[0], credential_model=credential_model)
        if credential_model == "none":
            instance = replace(instance, granted_scopes=(), scopes_known=False)
        spec = replace(spec, secret_store="", instance_provider=lambda: (instance,))
        with (
            offering(spec),
            mock.patch("hq.domains.control_plane.connection_views.web_principal", return_value=FINANCE),
        ):
            return self.client.get(reverse("control_plane:connections"))

    def test_a_keyless_connection_with_no_store_needs_no_key(self):
        response = self.page_for("none")

        # The row names it beside the connection, so its state cell does not repeat it.
        self.assertEqual(text(response).count("No key needed"), 1)
        self.assertNotContains(response, "Does not say where its secret is kept")

    def test_a_connection_with_a_key_must_say_where_it_is_kept(self):
        for model in ("scoped", "coarse", "unknown"):
            with self.subTest(model), self.assertRaisesRegex(ImproperlyConfigured, "secret_store"):
                self.page_for(model)

    def test_a_connection_that_does_not_say_its_credential_model_is_refused(self):
        made = {"id": "one", "label": "One", "kind": "example"}

        for unsaid in ("", "password"):
            with self.subTest(unsaid), self.assertRaises(ValueError) as refused:
                ConnectionInstance(**made, credential_model=unsaid)
            # The refusal names the field and every value it takes.
            for word in ("credential_model", "scoped", "coarse", "none", "unknown"):
                self.assertIn(word, str(refused.exception))


class GrantEvidenceTests(TestCase):
    """Permission is an evidence-backed relationship, derived from two declarations."""

    def ability(self, **overrides):
        base = {"name": "example.read", "label": "Read", "summary": "Read one example."}
        return ConnectionAbility(**{**base, **overrides})

    def instance(self, **overrides):
        base = {
            "id": "one",
            "label": "One",
            "kind": "example",
            "status": "good",
            "credential_model": "unknown",
        }
        return ConnectionInstance(**{**base, **overrides})

    def evidence(self, ability, instance):
        from hq.platform.application.connections.catalog import grant_evidence

        return grant_evidence(ability, instance)

    def test_every_pair_of_declarations_has_one_answer(self):
        scoped = self.ability(required_scopes=("a:read",), grant="scoped")
        cases = {
            # Keyless on either side: nothing to prove.
            (self.ability(grant="none"), self.instance(credential_model="coarse")): "not_applicable",
            (self.ability(), self.instance(credential_model="none")): "not_applicable",
            # Whole-account on either side satisfies anything, and says so.
            (self.ability(grant="coarse"), self.instance()): "coarse",
            (scoped, self.instance(credential_model="coarse")): "coarse",
            # A scoped requirement is checked scope by scope, when it can be.
            (
                scoped,
                self.instance(credential_model="scoped", scopes_known=True, granted_scopes=("a:read",)),
            ): "verified",
            (scoped, self.instance(credential_model="scoped", scopes_known=True, granted_scopes=())): "missing",
            (scoped, self.instance(credential_model="scoped")): "unknown",
            # Or against what its reads proved it holds or were refused.
            (scoped, self.instance(credential_model="scoped", granted_scopes=("a:read",))): "verified",
            (scoped, self.instance(credential_model="scoped", refused_scopes=("a:read",))): "missing",
            (self.ability(grant="scoped"), self.instance(credential_model="scoped")): "verified",
            # Nothing required: the provider could have been asked, or nothing is known.
            (self.ability(), self.instance(credential_model="scoped")): "unverified",
            (self.ability(), self.instance()): "undeclared",
        }
        for (ability, instance), expected in cases.items():
            with self.subTest(expected=expected):
                state, missing = self.evidence(ability, instance)
                self.assertEqual((state, bool(missing)), (expected, expected == "missing"))

    def test_authority_follows_the_evidence(self):
        from hq.platform.application.connections.catalog import connection_authority

        self.assertEqual(connection_authority(()), "none")
        self.assertEqual(connection_authority(("verified",)), "proven")
        self.assertEqual(connection_authority(("verified", "coarse")), "whole_account")
        self.assertEqual(connection_authority(("verified", "undeclared")), "undeclared")
        self.assertEqual(connection_authority(("unverified", "unknown")), "unknown")
        self.assertEqual(connection_authority(("verified", "missing")), "missing")

    def test_controller_connections_carry_their_providers_credential_model(self):
        for provider in ("ssh", "cloudflare_api"):
            connection(provider, provider, controller_id="controller", reaches=["example.test"])

        models = {item["label"]: (item["credential_model"], item["authority"]) for item in _standing(READER)}

        # A login key is the whole machine, and a token whose service has not said what it holds is unknown.
        self.assertEqual(models["ssh"], ("coarse", "whole_account"))
        self.assertEqual(models["cloudflare_api"], ("scoped", "unknown"))

    def test_a_credential_whose_provider_states_its_grants_is_judged_by_them(self):
        from hq.domains.control_plane.credential_reads import credential_permissions
        from hq.domains.control_plane.provider_adapters.github import granting

        from ..inventory_testing import store

        asked = granting(credential_permissions("github_app"))
        grants = {"a-full": asked, "a-short": {**asked, "deployments": "read"}}
        for ref in grants:
            connection("github_app", ref)
        store(
            "github.installation",
            *(
                {"connection_ref": ref, "installation": at, "account": "example", "permissions": held}
                for at, (ref, held) in enumerate(grants.items(), start=1)
            ),
        )

        by_ref = {item["label"]: item for item in _standing(READER) if item["family"] == "infrastructure.controllers"}

        # Granted everything HQ asks, each change it makes is proven, writes included.
        self.assertEqual(by_ref["a-full"]["authority"], "proven")
        # Short of one write, that write is what it lacks.
        self.assertEqual(by_ref["a-short"]["authority"], "missing")
