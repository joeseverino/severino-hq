"""Contract tests for the explicitly allowlisted plugin SDK."""

import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest import TestCase, mock

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase as DatabaseTestCase, tag
from django.utils import timezone

from hq.platform.application.action_links import Press, read_link
from hq.platform.core.testing import operator

from ..composed_providers import answered_by
from ..domains import domain_navigation
from ..findings.model import Finding, Level, Notice
from ..findings.steps import Do
from ..plugin_testing import importable, raising
from ..plugins import (
    PLUGIN_API_VERSION,
    NavigationItem,
    PluginIntegration,
    PluginManifest,
    describe_plugins,
    installed_integrations,
    installed_plugins,
    ordered_attention,
    plugin_capabilities,
    plugin_health,
)
from ..tables import Fact

# What the coupling scan walks past. Generated trees, virtualenvs and vendored
# assets are not host source, and the runtime image has neither `.git` nor git
# itself, so the scan must not depend on either.
SKIP_DIRECTORIES = frozenset(
    {
        ".claude",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "backups",
        "data",
        "exports",
        "media",
        "node_modules",
        "staticfiles",
        "var",
        "venv",
    }
)
SKIP_SUFFIXES = frozenset(
    {
        ".ico",
        ".jpeg",
        ".jpg",
        ".png",
        ".pyc",
        ".pyo",
        ".sqlite3",
        ".svg",
        ".woff2",
    }
)
# Developer-local environment files: gitignored, dockerignored, and the
# supported place to record where your extension checkouts are. Naming one there
# is configuration, not a dependency in the host.
SKIP_FILE_PREFIXES = (".env", "mise.local.toml")


def _installed_extension_names() -> dict[str, str]:
    """Each name an installed extension goes by (its id, distribution, apps' and
    urlconf's packages), to what kind of name it is. The synthetic ``example.``
    namespace exists to be named, so it is left out."""

    forbidden: dict[str, str] = {}
    for plugin in installed_plugins():
        if plugin.id.startswith("example."):
            continue
        forbidden[plugin.id] = "plugin id"
        forbidden[plugin.distribution] = "distribution"
        for app in plugin.django_apps:
            forbidden[app.partition(".")[0]] = "django app"
        if plugin.urlconf:
            forbidden[plugin.urlconf.partition(".")[0]] = "urlconf package"
    return forbidden


def _host_texts(root: Path) -> Iterator[tuple[Path, str]]:
    """Each host source file under ``root`` that is text, with its body: what the coupling scan reads."""

    for directory, subdirectories, filenames in os.walk(root):
        subdirectories[:] = [name for name in subdirectories if name not in SKIP_DIRECTORIES]
        for filename in filenames:
            path = Path(directory) / filename
            if path.suffix.lower() in SKIP_SUFFIXES or filename.startswith(SKIP_FILE_PREFIXES):
                continue
            try:
                body = path.read_text(encoding="utf-8")
            except OSError, UnicodeDecodeError:
                continue  # binary or unreadable: it is not carrying prose
            yield path, body


VALID = PluginManifest(
    id="example.notes",
    name="Example Notes",
    version="1.2.3",
    distribution="example-notes",
    source_repository="example/example-notes",
    source_workflow=".github/workflows/admit-plugin.yml",
    api_version=PLUGIN_API_VERSION,
    integration_provider="example.plugin:integration",
    navigation=(NavigationItem("Notes", "notes:list", "notes", 40),),
    operator_capabilities=("notes.read", "notes.write"),
    mcp_read_capabilities=("notes.read",),
)


@contextmanager
def composed(*manifests, integration=PluginIntegration, clear=False, **env):
    """HQ allowed ``manifests`` and no other, each by a module of its own. Admission
    is off unless ``clear`` drops what says so: a fixture has no signed approval,
    and this suite also runs inside the composed image, with DEBUG off."""

    modules = {
        f"example.plugin{n or ''}": {"manifest": each, "integration": integration} for n, each in enumerate(manifests)
    }
    allowed = {"SEVERINO_HQ_PLUGINS": ",".join(f"{name}:manifest" for name in modules)}
    off = {} if clear else {"SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION": "0"}
    with mock.patch.dict(os.environ, {**allowed, **off, **env}, clear=clear), importable(modules):
        yield


class PluginContractTests(TestCase):
    def test_the_host_source_never_names_an_installed_extension(self):
        """The host must not know which extensions exist, even by a mention (a
        docstring, a fixture, a default), since that is the first dependency.
        Imports are `hq.platform.core.plugin_validation`'s half; this is the other.

        The names come from the runtime composition, since a list of them here
        would be the coupling itself, so this speaks only where a set is
        composed. The tree is walked, never asked of git, which the image
        lacks. The composed suite hands it a copy of the whole checkout
        (`HQ_CHECKOUT_COPY`), since the worker, its procedure fixtures, the
        controller and the docs are host source the image leaves out; the
        image's own run reads what it holds.
        """

        forbidden = _installed_extension_names()
        if not forbidden:
            self.skipTest("no extensions composed; nothing for the host to know")

        # One alternation over each file rather than one pass per word: the
        # cost is the tree, not the tree times the extension count.
        needle = re.compile("|".join(re.escape(word) for word in sorted(forbidden)), re.IGNORECASE)
        kind_of = {word.lower(): kind for word, kind in forbidden.items()}

        root = Path(os.environ.get("HQ_CHECKOUT_COPY") or Path(__file__).resolve().parents[4])
        offenses: list[str] = []
        for path, body in _host_texts(root):
            found = needle.search(body)
            if found:
                word = found.group(0).lower()
                relative = path.relative_to(root)
                offenses.append(f"{relative}: {kind_of[word]} {word!r}")

        self.assertEqual(
            sorted(offenses),
            [],
            "the host names an installed extension, which is a dependency it is "
            "not supposed to have; use the synthetic example.* namespace",
        )

    def test_manifest_is_projected_into_every_registered_surface(self):
        with composed(VALID):
            self.assertEqual(installed_plugins(), (VALID,))
            # Into the one bar the host actually renders, beside its own
            # sections, not into a plugin-only projection nothing draws.
            self.assertLessEqual(set(VALID.navigation), set(domain_navigation()))
            self.assertEqual(plugin_capabilities("operator"), frozenset({"notes.read", "notes.write"}))
            self.assertEqual(plugin_capabilities("mcp_read"), frozenset({"notes.read"}))
            inventory = describe_plugins()
            self.assertEqual(inventory["schema_version"], PLUGIN_API_VERSION)
            self.assertEqual(inventory["plugins"][0]["id"], "example.notes")

    def test_a_bad_manifest_names_every_violation_at_once(self):
        with self.assertRaises(ImproperlyConfigured) as refused:
            # An agent reads what the operator does not hold, for an API HQ does not have.
            replace(VALID, distribution="not a distribution", api_version=999, mcp_read_capabilities=("notes.export",))
        named = {field for field, _ in refused.exception.violations}
        self.assertEqual(named, {"distribution", "api_version", "mcp_read_capabilities"})
        self.assertIn(repr(VALID.id), str(refused.exception))

    def test_a_set_that_takes_the_hosts_authority_or_each_others_names_is_refused(self):
        def mounted(name, prefix):
            mount = {"url_prefix": prefix, "urlconf": f"example_{name}.urls"}
            return replace(VALID, id=f"example.{name}", distribution=f"example-{name}", **mount)

        # Listed under mcp_read, a host write would reach read-only agents.
        write = "manage_infrastructure"
        host = replace(VALID, operator_capabilities=("notes.read", write), mcp_read_capabilities=(write,))
        for manifests, said in (
            ((host,), "host capability"),
            ((VALID, VALID), "."),
            ((mounted("first", "records/"), mounted("second", "records/")), "Duplicate plugin URL prefix"),
            ((mounted("first", "records/"), mounted("second", "records/archive/")), "prefixes overlap"),
        ):
            with self.subTest(said), composed(*manifests), self.assertRaisesRegex(ImproperlyConfigured, said):
                installed_plugins()

    def test_integration_surfaces_stay_lazy_and_independent(self):
        dashboard = mock.Mock(return_value=())
        health = mock.Mock(return_value=True)

        with composed(VALID, integration=lambda: PluginIntegration(dashboard=dashboard, health=health)):
            ((manifest, contribution),) = installed_integrations()
            self.assertEqual(manifest, VALID)
            # A provider of a shared composition is asked through a derivation;
            # every other is the extension's own callable.
            self.assertIs(contribution.health, health)
            self.assertEqual(answered_by(contribution.dashboard), answered_by(dashboard))
            health.assert_not_called()
            self.assertEqual(plugin_health(), {VALID.id: True})
            health.assert_called_once_with()
            dashboard.assert_not_called()

    def test_only_the_exact_set_cordon_approved_is_installed_in_production(self):
        policy = "c" * 64
        approval = {
            "ok": True,
            "schema_version": 1,
            "plugin": VALID.id,
            "version": VALID.version,
            "distribution": VALID.distribution,
            "host": "severino-hq",
            "plugin_api_version": PLUGIN_API_VERSION,
            "source_repository": VALID.source_repository,
            "source_workflow": VALID.source_workflow,
            "source_commit": "b" * 40,
            "signer_identity": f"https://github.com/{VALID.source_repository}/{VALID.source_workflow}@refs/heads/main",
            "oidc_issuer": "https://token.actions.githubusercontent.com",
            "artifact_sha256": "a" * 64,
            "policy_sha256": policy,
        }

        def admitted(*approvals, installed=VALID.version, **env):
            """What is installed where the image's lock holds ``approvals``."""

            with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as lock:
                json.dump({"schema_version": 1, "host": "severino-hq", "plugins": list(approvals)}, lock)
                lock.flush()
                # Unsaid, admission is required wherever DEBUG is off.
                held = {"SEVERINO_HQ_PLUGIN_LOCK": lock.name, "SEVERINO_HQ_PLUGIN_POLICY_SHA256": policy, **env}
                version = mock.patch("hq.platform.application.plugin_admission.package_version", return_value=installed)
                with composed(VALID, clear=True, DJANGO_DEBUG="0", **held), version:
                    return installed_plugins()

        self.assertEqual(admitted(approval), (VALID,))
        for said, approvals, changed in (
            ("PLUGIN_LOCK is required", [approval], {"SEVERINO_HQ_PLUGIN_LOCK": ""}),
            ("must be a lowercase SHA-256", [approval], {"SEVERINO_HQ_PLUGIN_POLICY_SHA256": ""}),
            ("does not exactly match", [], {}),
            ("does not exactly match", [approval, approval | {"plugin": "example.unknown"}], {}),
            ("must be unique", [approval, approval], {}),
            ("not canonical", [approval | {"extra": True}], {}),
            ("verdict", [approval | {"ok": False}], {}),
            ("another host", [approval | {"host": "example"}], {}),
            ("signer identity", [approval | {"signer_identity": "https://github.com/example/other"}], {}),
            ("OIDC issuer", [approval | {"oidc_issuer": "https://example.com"}], {}),
            ("Cordon policy", [approval | {"policy_sha256": "d" * 64}], {}),
            ("invalid artifact_sha256", [approval | {"artifact_sha256": "a"}], {}),
            ("invalid source commit", [approval | {"source_commit": "main"}], {}),
            ("version does not match its approval", [approval | {"version": "9.9.9"}], {}),
            ("installed 'example-notes' version does not match", [approval], {"installed": "9.9.9"}),
        ):
            with self.subTest(said), self.assertRaisesRegex(ImproperlyConfigured, said):
                admitted(*approvals, **changed)


@tag("source")
class PluginContractSourceTests(SimpleTestCase):
    """What the repository states about the plugin contract."""

    def test_every_host_path_the_admission_action_reads_exists(self):
        """An extension's admission checks this repository out as ``host``."""

        root = Path(__file__).resolve().parents[4]
        sources = (
            root / ".github" / "actions" / "admit-plugin" / "action.yml",
            *(root / ".github" / "workflows").glob("*.yml"),
        )
        named = {
            path
            for source in sources
            for path in re.findall(r"(?<![\w/])host/([A-Za-z0-9_./-]+\.[a-z]+)", source.read_text())
        }
        self.assertTrue(named, "the pattern found no host path, so it checks nothing")
        for path in sorted(named):
            with self.subTest(path=path):
                self.assertTrue((root / path).exists())

    def test_the_committed_inventory_stays_a_shape_and_not_a_list(self):
        """`composition/extensions.json` documents the format, never the set.

        The set is supplied at composition time through
        `COMPOSITION_EXTENSIONS`, so the host builds and runs identically with a
        different one, or with none. A committed list would make this file the
        thing that has to change to add an extension, which is the coupling the
        runtime variable exists to avoid.
        """

        root = Path(__file__).resolve().parents[4]
        document = json.loads((root / "composition" / "extensions.json").read_text(encoding="utf-8"))
        self.assertEqual(
            document["extensions"],
            [],
            "the installed set belongs in COMPOSITION_EXTENSIONS at composition time, not in the host source",
        )
        self.assertEqual(document["retired"], [], "a retired extension is named in the secret, not here")


def wrong(claim: str, severity: str = "serious", rule: str = "example-a") -> Finding:
    return Finding(rule=rule, part=claim, crossed=Level(severity), claim=claim, gist="Example.")


class AttentionContractTests(DatabaseTestCase):
    """An extension's rules reach the queue as the host's do: what asks for a
    person, most urgent first across extensions, each under its source."""

    def _gather(self, *siblings, reader=None):
        from ..plugin_testing import installed
        from ..plugins import plugin_attention_items

        # The siblings' items alone: an extension the suite loads raises its own beside them.
        ids = {manifest.id for manifest, _ in siblings}
        with installed(*siblings):
            return [entry for entry in plugin_attention_items(reader=reader or operator()) if entry["source_id"] in ids]

    def test_what_asks_for_a_person_is_gathered_most_urgent_first_under_its_source(self):
        from ..plugin_testing import sibling

        calm = (wrong("Fine", "good"), wrong("Context", "neutral"), wrong("A watch", "attention"))
        urgent = raising("example-b", wrong("B urgent", rule="example-b"))
        gathered = self._gather(
            sibling(identifier="example.a", name="Aaa", findings=(raising("example-a", *calm),)),
            sibling(identifier="example.b", name="Bbb", findings=(urgent,)),
        )
        # Severity must beat source ordering, or the urgent item hides below.
        self.assertEqual([(e["title"], e["source"]) for e in gathered], [("B urgent", "Bbb"), ("A watch", "Aaa")])

    def test_an_item_its_reader_dismissed_is_left_out_for_them_alone(self):
        """A page that lists the queue's items lists what Needs you shows its
        reader: one they dismissed there is gone, and only for them."""

        from ..action_items import SetAsideCommand, set_items_aside
        from ..dashboard import work_queue
        from ..plugin_testing import installed, sibling
        from ..security import web_principal

        found = sibling(identifier="example.demo", name="Demo", findings=(raising("example-a", wrong("Dismissed")),))
        dismissing, other = operator(), operator(username="other")
        with installed(found):
            (row,) = [row for row in work_queue() if row["source_id"] == "example.demo"]
            set_items_aside(SetAsideCommand(rows={row["key"]: row["revision"]}), principal=web_principal(dismissing))

        self.assertEqual(self._gather(found, reader=dismissing), [])
        self.assertEqual([e["title"] for e in self._gather(found, reader=other)], ["Dismissed"])


class ComposedPluginTestKitTests(TestCase):
    """The kit itself: a plugin must be able to see a sibling in its own suite.

    Per-repo CI loads one extension. Anything that composes across them is
    otherwise only tested alone.
    """

    def test_a_sibling_gives_the_dashboard_its_cards_and_overview_and_leaves_with_its_test(self):
        from ..plugin_testing import ComposedPluginTestCase, sibling
        from ..plugins import plugin_dashboard_sections, plugin_overviews
        from ..ui import DomainOverview

        card = {"id": "alpha-open", "label": "Open", "value": "Clear", "url": "/alpha/"}
        overview = DomainOverview("Current state.", "/alpha/", (Fact("Open", "3"),))
        siblings = (sibling(cards=(card,), overview=overview),)
        case = type("Case", (ComposedPluginTestCase, TestCase), {"siblings": siblings})("run")
        case.setUp()
        self.addCleanup(case.doCleanups)

        shown = {section["id"]: section for section in plugin_dashboard_sections()}["example.alpha"]
        self.assertEqual((shown["cards"], shown["url"]), ((card,), "/alpha/"))
        overviews = {section["id"]: section["overview"] for section in plugin_overviews()}
        self.assertEqual(overviews["example.alpha"], overview)

        case.doCleanups()
        self.assertNotIn("example.alpha", [item.id for item in installed_plugins()])
        # A sibling that took a real id would replace the extension under test with a stub.
        with self.assertRaises(ValueError):
            sibling(identifier="acme.records")


class AttentionOrderTests(SimpleTestCase):
    def entry(self, title, status="attention", *, since=None, notice=None, source="Example", actions=()):
        from ..findings.model import Finding

        finding = Finding(
            rule="example",
            subject=title,
            crossed=Level(status),
            claim=title,
            gist="Example.",
            since=since,
            notice=notice,
            steps=actions or (Do("Fix it.", label="Fix it"),),
        )
        return {"finding": finding, "source": source, "source_id": "example"}

    def test_within_one_urgency_what_hq_fixes_in_one_press_comes_first(self):
        from ..integration_specs import Refused

        def refusal(_capability, target, _given):
            return Refused("Not now.", settles=False) if target == "refused" else None

        fix = Press("infrastructure.resource.start", "runs")
        old = timezone.now() - timedelta(days=30)
        entries = [
            self.entry("a page", since=old, actions=(replace(fix, page=read_link("open", "Open", "/example/")),)),
            self.entry("refused", since=old, actions=(replace(fix, target="refused"),)),
            self.entry("one press", actions=(fix,)),
            self.entry("serious", status="serious", since=old),
        ]

        with mock.patch("hq.platform.application.action_links.capabilities.refusal", refusal):
            order = [entry["finding"].said for entry in ordered_attention(entries)]

        self.assertEqual(order[:2], ["serious", "one press"])

    def test_severity_then_what_needs_doing_then_the_longest_standing(self):
        now = timezone.now()
        entries = [
            self.entry("a notice", notice=Notice("example-occurrence"), since=now - timedelta(days=30)),
            self.entry("undated"),
            self.entry("newer", since=now - timedelta(days=1)),
            self.entry("older", since=now - timedelta(days=9), source="Zulu"),
            self.entry("serious", status="serious"),
        ]

        order = [entry["finding"].said for entry in ordered_attention(entries)]

        self.assertEqual(order, ["serious", "older", "newer", "undated", "a notice"])


class DemoPageTests(DatabaseTestCase):
    """Each installed extension's demo, held to the pages it names: the layout
    gate and dev:look read them, and an extension's CI runs this beside its own."""

    def test_each_page_an_extensions_demo_names_answers_for_the_showcases_owner(self):
        from hq.platform.core import seeds
        from hq.platform.core.example_estate.testing import throwaway_media

        with throwaway_media(), seeds.built("showcase") as owner:
            pages = seeds.demo_pages()
            if not pages:
                self.skipTest("No extension installed here writes a demo.")
            self.client.force_login(owner)
            for address in pages:
                with self.subTest(address):
                    self.assertEqual(self.client.get(address).status_code, 200)
