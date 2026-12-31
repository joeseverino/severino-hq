"""How the code is laid out: delivery adapters and its dependencies."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase, tag
from starlette.staticfiles import StaticFiles
from starlette_compress import CompressMiddleware

from hq.platform.core.network import TrustedNetworkASGI
from hq.platform.core.static import CachedStaticFiles


class DeliveryAdapterArchitectureTests(SimpleTestCase):
    """Which module may import which is pyproject.toml's import contracts, held by lint:imports."""

    def test_asgi_routes_static_assets_before_django(self):
        from django.conf import settings

        from hq.config import asgi
        from hq.config.asgi import application

        static_route, django_route = application.routes[-2:]
        self.assertEqual(static_route.path, "/static")
        # Outermost, because this mount is above the Django stack and would
        # otherwise be the one thing an untrusted caller could still fetch.
        self.assertIsInstance(static_route.app, TrustedNetworkASGI)
        # Nothing between the gate and the files: an asset is compressed when
        # the image is built, never while it is served.
        self.assertIsInstance(static_route.app.app, StaticFiles)
        self.assertIsInstance(static_route.app.app, CachedStaticFiles)
        self.assertEqual(django_route.path, "")
        # Django's own stack, with one compressor around it and none inside,
        # so no answer is encoded twice or by the coding a client takes least.
        self.assertIsInstance(django_route.app, CompressMiddleware)
        self.assertIs(django_route.app.app, asgi.django_application)
        # And no second server of the static files.
        second = [name for name in settings.MIDDLEWARE if re.search("gzip|static|whitenoise", name.lower())]
        self.assertEqual(second, [])


@tag("source")
class RuntimeDependencyTests(SimpleTestCase):
    """lint:deptry holds every dependency to host code's imports, less the
    per-rule ignores in pyproject.toml. deptry says nothing of an ignore that
    has gone stale, so this holds each to a finding it would report."""

    def test_every_finding_deptry_ignores_is_one_it_would_report(self):
        import json
        import subprocess
        import sys
        import tomllib

        root = Path(__file__).resolve().parents[4]
        ignored = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["deptry"]["per_rule_ignores"]
        # The packages lint:deptry reads, as its run line names them.
        task = tomllib.loads((root / "mise-tasks" / "lint.toml").read_text())["lint:deptry"]["run"]
        packages = task.split("deptry", 1)[1].split()
        with TemporaryDirectory() as scratch:
            report = Path(scratch) / "deptry.json"
            # A --per-rule-ignores replaces the table, so every rule runs with no ignore.
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "deptry",
                    *packages,
                    "--per-rule-ignores",
                    "DEP001=",
                    "--json-output",
                    report,
                ],
                cwd=root,
                capture_output=True,
                check=False,
            )
            findings = json.loads(report.read_text())

        reported = {
            rule: sorted({each["module"] for each in findings if each["error"]["code"] == rule}) for rule in ignored
        }
        self.assertEqual(reported, {rule: sorted(modules) for rule, modules in ignored.items()})
