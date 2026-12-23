"""An extension's identity is read from its package, and the plugin API from the host it is admitted against."""

import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from hq.platform.application.plugins import PLUGIN_API_VERSION
from tools.pipeline import plugin_identity

ROOT = Path(__file__).resolve().parents[3]


class PluginIdentityTests(SimpleTestCase):
    def package(self, manifest: str = "", name: str = "example-alpha", **fields: str) -> Path:
        """A package of ``name`` whose manifest is ``manifest``, or declares example.alpha with ``fields`` over it."""

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        declared = {
            "id": '"example.alpha"',
            "distribution": '"example-alpha"',
            "django_apps": '("example_alpha",)',
        } | fields
        body = ", ".join(f"{key}={value}" for key, value in declared.items())
        (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "1.0"\n')
        source = root / "src" / "example_alpha"
        source.mkdir(parents=True)
        (source / "plugin.py").write_text(
            manifest or f"from hq_sdk.plugin import PluginManifest\nplugin = PluginManifest({body})\n"
        )
        return root

    def test_an_admission_reads_the_packages_identity_and_the_plugin_api_this_host_speaks(self):
        printed = subprocess.run(
            [sys.executable, "-P", "-m", "tools.pipeline.plugin_identity", str(self.package())],
            env={"PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(
            dict(line.split("=", 1) for line in printed.splitlines()),
            {
                "distribution": "example-alpha",
                "plugin-id": "example.alpha",
                "plugin-reference": "example_alpha.plugin:plugin",
                "django-app": "example_alpha",
                "plugin-api-version": str(PLUGIN_API_VERSION),
            },
        )

    def test_a_package_that_disagrees_with_itself_or_its_repository_is_refused(self):
        repository = "owner/example-extensions"
        named = {"source_repository": f'"{repository}"'}
        plugin_identity.identity(self.package(**named), repository)
        for reason, package in (
            ("distribution", self.package(distribution='"example-beta"')),
            ("django_apps", self.package(django_apps='("other",)')),
            ("a literal", self.package(id="IDENTIFIER", **named)),
            ("no module-level", self.package("plugin = make()\n")),
            (repository, self.package(source_repository='"owner/example-alpha"')),
            ("src/example_gamma/plugin.py", self.package(name="example-gamma")),
        ):
            with self.subTest(reason=reason):
                with self.assertRaises(SystemExit) as refused:
                    plugin_identity.identity(package, repository)
                self.assertIn(reason, str(refused.exception))

    def test_a_host_that_declares_no_plugin_api_is_refused(self):
        with self.assertRaises(SystemExit):
            plugin_identity.spoken("plugins.py", "PLUGIN_API_VERSION = compute()\n")
