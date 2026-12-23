"""The debug toolbar is a development layer and never reaches production.

Settings are loaded in a fresh process per case, because the switch is read
once at import and the suite's own settings always have it off.
"""

import importlib.util
import json
import subprocess
import sys

from django.test import SimpleTestCase

from hq.config.devtools import DEBUG_TOOLBAR_APP, DEBUG_TOOLBAR_MIDDLEWARE, TRUSTED_TYPES_DIRECTIVES
from hq.platform.core.tests.test_settings_env import REPO_ROOT, subprocess_env

INSTALLED = importlib.util.find_spec(DEBUG_TOOLBAR_APP) is not None

PROBE = "; ".join(
    [
        "import json",
        "from hq.config import settings as s",
        (
            "print(json.dumps({"
            "'enabled': s.SEVERINO_DEBUG_TOOLBAR,"
            f"'app': {DEBUG_TOOLBAR_APP!r} in s.INSTALLED_APPS,"
            f"'middleware': {DEBUG_TOOLBAR_MIDDLEWARE!r} in s.MIDDLEWARE,"
            "'csp': sorted(s.SECURE_CSP),"
            "'internal_ips': getattr(s, 'INTERNAL_IPS', []),"
            "}))"
        ),
    ]
)


def load_settings(**env: str) -> dict:
    result = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=REPO_ROOT,
        env=subprocess_env(
            drop=("DJANGO_DEBUG", "SEVERINO_DEBUG_TOOLBAR", "SEVERINO_DEBUG_TOOLBAR_IPS"),
            DJANGO_SECRET_KEY="devtools-probe-key-0123456789abcdef0123456789abcdef",
            **env,
        ),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


class ProductionSettingsTests(SimpleTestCase):
    def test_it_is_installed_only_with_debug_and_the_flag_where_it_is_importable(self):
        for debug, flag, installed in (
            ("0", {"SEVERINO_DEBUG_TOOLBAR": "1"}, False),
            ("1", {}, False),
            ("1", {"SEVERINO_DEBUG_TOOLBAR": "maybe"}, False),
            # The host image has none: asked for, and still absent.
            ("1", {"SEVERINO_DEBUG_TOOLBAR": "1"}, INSTALLED),
        ):
            with self.subTest(debug=debug, **flag):
                loaded = load_settings(DJANGO_DEBUG=debug, **flag)
                self.assertEqual({loaded["enabled"], loaded["app"], loaded["middleware"]}, {installed})
                self.assertIn("script-src", loaded["csp"])
                self.assertEqual(
                    TRUSTED_TYPES_DIRECTIVES & set(loaded["csp"]), set() if installed else TRUSTED_TYPES_DIRECTIVES
                )
                self.assertEqual(loaded["internal_ips"], ["127.0.0.1", "::1"] if installed else [])
