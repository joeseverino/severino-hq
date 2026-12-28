"""What the registry refuses to emit for the controller, and what production cannot run without."""

import json
import subprocess
import sys
from dataclasses import replace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, tag

from hq.domains.control_plane import bridge_registry
from hq.domains.control_plane.provider_adapters import caddy
from hq.platform.core.tests.test_settings_env import REPO_ROOT, subprocess_env


class DeclarationTests(SimpleTestCase):
    def test_two_declarations_that_differ_under_one_name_are_refused(self):
        other = replace(caddy.SHARED[0], schema=dict[str, str], description="Another.")
        with (
            patch.object(caddy, "SHARED", (*caddy.SHARED, other)),
            self.assertRaisesMessage(ValueError, "Two declarations"),
        ):
            bridge_registry.schemas()

    def test_two_values_under_one_constant_are_refused(self):
        with self.assertRaisesMessage(ValueError, "its own controller constant"):
            bridge_registry._enumeration("Example", ("example.a_b", "example_a.b"), "Example")


def _production(**env: str) -> subprocess.CompletedProcess:
    """Settings loaded as production loads them, from ``env`` and nothing the caller set.

    Prints each required variable's setting, by the name settings give it.
    """

    probe = "; ".join(
        [
            "import json",
            "from hq.config import settings as s",
            "print(json.dumps({name: getattr(s, name.removeprefix('DJANGO_')) for name in s.REQUIRED_APP_VARIABLES}))",
        ]
    )
    return subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=subprocess_env(
            drop=(
                "SEVERINO_APP_ENV_PATH",
                "DJANGO_CSRF_TRUSTED_ORIGINS",
                *settings.REQUIRED_APP_VARIABLES,
            ),
            DJANGO_DEBUG="0",
            **env,
        ),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# A value for each required variable, as an application environment item holds it.
_VALUES = {
    "DJANGO_SECRET_KEY": "required-probe-key-0123456789abcdef0123456789abcdef",
    "DJANGO_ALLOWED_HOSTS": "hq.example.com",
}


@tag("source")
class RequiredAppVariablesTests(SimpleTestCase):
    """The renderer refuses an item without what production cannot run without, and nothing else."""

    def test_production_serves_on_them_all_and_without_none_of_them(self):
        """A setting production needs and the list lacks fails here, as does one listed that it runs without."""

        self.assertEqual(set(_VALUES), set(settings.REQUIRED_APP_VARIABLES))
        for missing in ("", *settings.REQUIRED_APP_VARIABLES):
            with self.subTest(missing=missing):
                loaded = _production(**{name: value for name, value in _VALUES.items() if name != missing})
                if loaded.returncode:
                    self.assertIn(missing or "nothing is missing", loaded.stderr)
                    continue
                # A setting left empty serves nobody: with no host named, only HQ's own health check is answered.
                held = json.loads(loaded.stdout.strip().splitlines()[-1]).items()
                empty = [name for name, value in held if value in ("", ["127.0.0.1"])]
                self.assertEqual(empty, [missing] if missing else [])
