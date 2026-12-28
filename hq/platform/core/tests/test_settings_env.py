"""What HQ's settings make of the environment they are started with.

Settings are read once, as they are imported, so each environment is loaded in
a process of its own, by whichever command is run: settings.py loads the app
env file itself, so a bare ``python -c`` starts as the server does.
"""

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, override_settings, tag

from hq.config.devtools import DEBUG_TOOLBAR_APP, DEBUG_TOOLBAR_MIDDLEWARE, TRUSTED_TYPES_DIRECTIVES
from hq.platform.application.code_identity import HOST
from hq.platform.application.tests.facts import TOP, Found, grouped, imports, package_of, scan
from hq.platform.core import checks

REPO_ROOT = Path(__file__).resolve().parents[4]

# Names that switch the extension set on. Cleared from every subprocess below,
# because these tests are about one thing (whether settings can read the
# mounted env file) and inherit the caller's environment to prove it works
# from a bare process.
#
# Left inherited, they make this file fail whenever it runs with extensions
# installed, which is precisely the pass that is meant to catch problems before
# a merge. A subprocess here starts with no DJANGO_DEBUG, so admission switches
# itself on, looks for the signed lock a composed image would have supplied, and
# refuses to start: a true statement about a situation none of these tests are
# describing. It is the failure the composed suite (`mise run test --composed`)
# exists to catch: a host test that quietly assumes nothing is installed.
PLUGIN_ENV = (
    "SEVERINO_HQ_PLUGINS",
    "SEVERINO_HQ_PLUGIN_LOCK",
    "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION",
)


def subprocess_env(*, drop: tuple[str, ...] = (), **overrides: str) -> dict[str, str]:
    """The caller's environment, minus the extension set, plus overrides."""

    removed = set(PLUGIN_ENV) | set(drop)
    env = {key: value for key, value in os.environ.items() if key not in removed}
    env.update(overrides)
    return env


def started(script: str, *, drop: tuple[str, ...] = (), **env: str) -> subprocess.CompletedProcess:
    """``script`` run in a process of its own, under the caller's environment less ``drop``, plus ``env``."""

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=subprocess_env(drop=drop, **env),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def answered(script: str, *, drop: tuple[str, ...] = (), **env: str):
    """What ``script``, ``started`` so, prints last, read as JSON."""

    result = started(script, drop=drop, **env)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


# Every switch a setting below is read from, so the inherited environment
# cannot decide what is being measured.
DECIDED_HERE = (
    "DJANGO_DEBUG",
    "DJANGO_SECRET_KEY",
    "DJANGO_TEMPLATE_CACHE",
    "DJANGO_WHITENOISE_AUTOREFRESH",
    "HQ_DEV_ACCOUNT",
    "HQ_DEV_PROFILE",
    "SEVERINO_ADDRESS",
    "SEVERINO_APP_ENV_PATH",
    "SEVERINO_CLIENT_KEY",
    "SEVERINO_DATABASE_PATH",
    "SEVERINO_DEBUG_TOOLBAR",
    "SEVERINO_DEBUG_TOOLBAR_IPS",
    "SEVERINO_FINDINGS_AUTO_REMEDY",
    "SEVERINO_OIDC_ISSUER",
    "SEVERINO_SANDBOX",
    # This run's own directory: a process inside it is part of the run.
    "SEVERINO_TEST_RUN",
)
# What every process is started with; the probe opens no database.
REQUIRED = {
    "DJANGO_SECRET_KEY": "settings-probe-key-not-a-real-secret-only-for-this-test",
    "SEVERINO_DATABASE_PATH": os.devnull,
}


def settings_of(*names: str, **env: str) -> dict:
    """Each setting ``names`` lists, as HQ started under ``env`` reads it."""

    script = (
        "import json; from hq.config import settings as s; "
        f"print(json.dumps({{name: getattr(s, name) for name in {names!r}}}))"
    )
    return answered(script, drop=DECIDED_HERE, **env)


class StartedSettingsTests(SimpleTestCase):
    def test_a_server_told_nothing_is_a_production_one_and_debug_makes_it_a_development_one(self):
        # What nobody chose is the closed choice: no name but this machine's, no
        # key's holder, and nothing HQ does with nobody asking.
        expected = {
            "DEBUG": (False, True),
            "SESSION_COOKIE_SECURE": (True, False),
            "CSRF_COOKIE_SECURE": (True, False),
            # A cookie no neighboring host can have written, where the browser
            # will keep it: it refuses the prefix on one that is not Secure.
            "SESSION_COOKIE_NAME": ("__Host-sessionid", "sessionid"),
            "CSRF_COOKIE_NAME": ("__Host-csrftoken", "csrftoken"),
            "TEMPLATE_CACHE": (True, False),
            "STATIC_LIVE": (False, True),
            "ALLOWED_HOSTS": (["localhost", "127.0.0.1", "[::1]"],) * 2,
            "SEVERINO_SITE_HOST": ("localhost", "localhost"),
            "SECURE_SSL_REDIRECT": (False, False),
            "PASSWORD_HASHERS": (["hq.platform.core.hashers.Argon2PasswordHasher"],) * 2,
            "SEVERINO_CLIENT_KEY": ("", "file"),
            "SEVERINO_FINDINGS_AUTO_REMEDY": (False, True),
            # An account named to either is still offered no sign-in link: only a scratch server has one.
            "SEVERINO_SCRATCH_ACCOUNT": ("", ""),
        }
        production = settings_of(*expected, "SECURE_CSP", **REQUIRED, HQ_DEV_ACCOUNT="operator")
        development = settings_of(
            *expected,
            "SECURE_CSP",
            **REQUIRED,
            DJANGO_DEBUG="1",
            HQ_DEV_PROFILE="secure",
            HQ_DEV_ACCOUNT="operator",
            SEVERINO_FINDINGS_AUTO_REMEDY="1",
            SEVERINO_OIDC_ISSUER="https://sso.example.com/realm",
        )
        for name, (told_nothing, told) in expected.items():
            with self.subTest(name):
                self.assertEqual((production[name], development[name]), (told_nothing, told))
        # An expired session's form follows its redirect to the provider, and nowhere else.
        self.assertEqual(production["SECURE_CSP"]["form-action"], ["'self'"])
        self.assertEqual(development["SECURE_CSP"]["form-action"], ["'self'", "https://sso.example.com"])
        unread = settings_of("SECURE_CSP", **REQUIRED, SEVERINO_OIDC_ISSUER="sso.example.com")
        self.assertEqual(unread["SECURE_CSP"]["form-action"], ["'self'"])

    def test_how_hq_is_reached_follows_from_its_address_alone(self):
        address = "https://hq.example.com"
        # What an application environment written for an earlier release may still say.
        earlier = {
            "DJANGO_ALLOWED_HOSTS": "other.example.com",
            "DJANGO_CSRF_TRUSTED_ORIGINS": "https://other.example.com",
            "DJANGO_BEHIND_TLS_PROXY": "0",
            "SEVERINO_SITE_HOST": "other.example.com",
        }
        expected = {
            "SEVERINO_SITE_HOST": "hq.example.com",
            "ALLOWED_HOSTS": ["hq.example.com", "127.0.0.1", "localhost", "[::1]"],
            "CSRF_TRUSTED_ORIGINS": [address],
            "SECURE_SSL_REDIRECT": True,
            "SECURE_SSL_HOST": "hq.example.com",
            "SESSION_COOKIE_SECURE": True,
            "CSRF_COOKIE_SECURE": True,
        }
        for debug in ("0", "1"):
            with self.subTest(debug=debug):
                read = settings_of(*expected, **REQUIRED, **earlier, DJANGO_DEBUG=debug, SEVERINO_ADDRESS=address)
                self.assertEqual(read, expected)
        # Reached over plain HTTP, a browser keeps its cookies and nothing sends it to HTTPS.
        plain = settings_of(
            "SESSION_COOKIE_SECURE", "SECURE_SSL_REDIRECT", **REQUIRED, SEVERINO_ADDRESS="http://127.0.0.1:8000"
        )
        self.assertEqual(set(plain.values()), {False})
        for refused in ("hq.example.com", "https://hq.example.com/", "ftp://hq.example.com"):
            with self.subTest(refused):
                result = started(
                    "from hq.config import settings", drop=DECIDED_HERE, **REQUIRED, SEVERINO_ADDRESS=refused
                )
                self.assertIn("SEVERINO_ADDRESS is a scheme and a name", result.stderr)

    def test_the_debug_toolbar_is_installed_only_with_debug_and_its_flag_where_it_is_importable(self):
        importable = importlib.util.find_spec(DEBUG_TOOLBAR_APP) is not None
        names = ("SEVERINO_DEBUG_TOOLBAR", "INSTALLED_APPS", "MIDDLEWARE", "SECURE_CSP")
        for debug, flag, installed in (("0", "1", False), ("1", "maybe", False), ("1", "1", importable)):
            with self.subTest(debug=debug, flag=flag):
                read = settings_of(*names, **REQUIRED, DJANGO_DEBUG=debug, SEVERINO_DEBUG_TOOLBAR=flag)
                held = {
                    read["SEVERINO_DEBUG_TOOLBAR"],
                    DEBUG_TOOLBAR_APP in read["INSTALLED_APPS"],
                    DEBUG_TOOLBAR_MIDDLEWARE in read["MIDDLEWARE"],
                    # Its panels need markup the policy refuses.
                    not set(read["SECURE_CSP"]) & TRUSTED_TYPES_DIRECTIVES,
                }
                self.assertEqual(held, {installed})

    def test_no_server_starts_without_its_signing_key_or_database(self):
        for debug in ("0", "1"):
            for missing in REQUIRED:
                with self.subTest(DJANGO_DEBUG=debug, missing=missing):
                    given = {name: value for name, value in REQUIRED.items() if name != missing}
                    result = started("from hq.config import settings", drop=DECIDED_HERE, DJANGO_DEBUG=debug, **given)

                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(missing, result.stderr)
                    self.assertIn("mise run manage", result.stderr)

    def test_the_app_env_file_is_read_as_a_shell_quotes_it_and_the_real_environment_wins(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "app.env"
        path.write_text(
            "DJANGO_SECRET_KEY='file-secret-key-0123456789abcdef'\nDJANGO_TIME_ZONE='Europe/Rome'\n",
            encoding="utf-8",
        )

        read = settings_of(
            "SECRET_KEY",
            "TIME_ZONE",
            SEVERINO_APP_ENV_PATH=str(path),
            SEVERINO_DATABASE_PATH=os.devnull,
            DJANGO_TIME_ZONE="UTC",
        )

        self.assertEqual(read["SECRET_KEY"], "file-secret-key-0123456789abcdef")
        self.assertEqual(read["TIME_ZONE"], "UTC")

    def test_static_files_served_live_outside_development_fail_the_deployment_check(self):
        for live, debug, problems in ((True, False, ["hq.E110"]), (True, True, []), (False, False, [])):
            with self.subTest(live=live, debug=debug), override_settings(STATIC_LIVE=live, DEBUG=debug):
                self.assertEqual([found.id for found in checks.static_live_needs_debug()], problems)


class EnvSecretTests(SimpleTestCase):
    NAME = "SEVERINO_TEST_SECRET"

    def test_a_secret_is_read_from_its_file_where_one_is_named(self):
        from hq.config.settings import env_secret

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret"
            path.write_text("example\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {f"{self.NAME}_FILE": str(path)}):
                # What an application environment still says beside it is not read.
                os.environ[self.NAME] = "other"
                self.assertEqual(env_secret(self.NAME), "example")


# ----- The configuration table ------------------------------------------------

TABLE = REPO_ROOT / "docs" / "Deployment.md"
TABLE_SECTION = "## Configuration"
SET_BY = {"installer", "platform", "development"}
# Settings' readers. env_secret also reads NAME_FILE.
READERS = {"env_str", "env_bool", "env_list", "env_secret"}
# How mise hands a task its arguments; the task's --help lists them.
TASK_ARGUMENT = "usage_"


def _argument(position: int, key: str) -> dict:
    """A call whose argument at ``position``, a positional one, is ``key``."""

    return {
        "kind": "call",
        "has": {
            "field": "arguments",
            "has": {
                "nthChild": position + 1,
                "pattern": key,
                "not": {"any": [{"kind": kind} for kind in ("keyword_argument", "list_splat", "dictionary_splat")]},
            },
        },
    }


def _reads(key: str) -> list[dict]:
    """Each form of a read of the environment variable ``key`` names: a reader's
    or a getenv's first argument, an environ subscript that is not written, or
    a test of membership in environ."""

    environ = r"(^|\.)environ$"
    return [
        {
            "all": [
                {
                    "kind": "call",
                    "has": {
                        "field": "function",
                        "pattern": "$READER",
                        "regex": rf"^({'|'.join(sorted(READERS))})$|\.getenv$|(^|\.)environ\.get$",
                    },
                },
                _argument(0, key),
            ]
        },
        {
            "kind": "subscript",
            "all": [
                {"kind": "subscript", "has": {"field": "value", "regex": environ}},
                {"kind": "subscript", "has": {"field": "subscript", "pattern": key}},
            ],
            "not": {
                "any": [
                    {"inside": {"kind": "assignment", "field": "left"}},
                    {"inside": {"kind": "augmented_assignment", "field": "left"}},
                    {"inside": {"kind": "delete_statement", "stopBy": "end"}},
                ]
            },
        },
        {
            "kind": "comparison_operator",
            "any": [{"pattern": f"{key} in $ENVIRON"}, {"pattern": f"{key} not in $ENVIRON"}],
            "has": {"nthChild": {"position": 1, "reverse": True}, "regex": environ},
        },
    ]


# Every read, each module-level constant a key may name, and each read of the
# variable a parameter of its function names, with the function.
RULES = {
    "read": {"any": _reads("$KEY")},
    "constant": {"pattern": "$NAME = $VALUE", **TOP},
    "forwarded": {
        "any": _reads("$P"),
        "inside": {
            "stopBy": "end",
            "kind": "function_definition",
            "all": [
                {"kind": "function_definition", "has": {"field": "name", "pattern": "$NAME"}},
                {
                    "kind": "function_definition",
                    "has": {
                        "field": "parameters",
                        "pattern": "$PARAMETERS",
                        "has": {"stopBy": "end", "kind": "identifier", "pattern": "$P"},
                    },
                },
            ],
        },
    },
}


def environment_reads(*paths: Path) -> tuple[dict[str, set[Path]], list[Found]]:
    """Every environment variable the modules under ``paths``, less their
    tests, read by name, directly or through a function of their own that is
    handed it, with the modules that read it; and each read whose name none
    of them spells, so a guard over the names fails on it rather than reading
    past it. A name is spelled by a literal, a constant of the module, or a
    constant of the module it is imported from."""

    found = grouped(scan(RULES, *paths, tests=False))
    constants = {(each.path, each.captured["NAME"]): each.value("VALUE") for each in found.get("constant", [])}
    forwarders, handed = _forwarders(found.get("forwarded", []))
    reads = [
        *(
            each
            for each in found.get("read", [])
            if (each.path, each.start) not in handed and not _handed_on(each, forwarders, found.get("forwarded", []))
        ),
        *_forwarded_reads(forwarders),
    ]
    names: dict[str, set[Path]] = {}
    unnamed = []
    for each in reads:
        key = each.captured["KEY"]
        name = each.value("KEY")
        if not isinstance(name, str):
            name = constants.get((each.path, key)) if key.isidentifier() else None
        if not isinstance(name, str):
            name = _imported_constant(each.path, key)
        if not isinstance(name, str):
            unnamed.append(each)
            continue
        spelled = [name, f"{name}_FILE"] if each.captured.get("READER") == "env_secret" else [name]
        for one in spelled:
            if not one.startswith(TASK_ARGUMENT):
                names.setdefault(one, set()).add(each.path)
    return names, unnamed


def _imported_constant(path: Path, key: str) -> object:
    """The value of the constant ``key`` names through an import of ``path``'s
    (``turn.SHARE``, or ``DATABASE`` from ``from hq.config.sandbox import
    DATABASE``), or None."""

    bound, _, attribute = key.partition(".")
    if not bound.isidentifier() or (attribute and not attribute.isidentifier()) or "." in attribute:
        return None
    for each in imports(path):
        if bound not in each.bound():
            continue
        source = each.source
        if source is not None and source.startswith("."):
            if not path.is_relative_to(REPO_ROOT):
                continue
            source = each.modules(package_of(path))[0]
        for name, alias in each.names:
            if (alias or name.partition(".")[0]) != bound:
                continue
            if source is None:
                module, constant = name, attribute
            elif attribute:
                module, constant = f"{source}.{name}", attribute
            else:
                module, constant = source, name
            if not constant:
                continue
            for source in (
                REPO_ROOT / f"{module.replace('.', '/')}.py",
                REPO_ROOT / module.replace(".", "/") / "__init__.py",
            ):
                if source.is_file():
                    for found in scan({"constant": RULES["constant"]}, source):
                        if found.captured["NAME"] == constant:
                            return found.value("VALUE")
    return None


def _forwarders(forwarded) -> tuple[dict[tuple[Path, str], int], set[tuple[Path, int]]]:
    """Each function of a module's own that hands one of its parameters to a
    read, by its module and name, to that parameter's position; and where each
    such read is, which names no variable until the function is called."""

    forwarders, handed = {}, set()
    for each in forwarded:
        (signature,) = ast.parse(f"def _{each.captured['PARAMETERS']}: pass").body
        assert isinstance(signature, ast.FunctionDef)
        parameters = [argument.arg for argument in signature.args.args]
        if each.captured["P"] in parameters:
            forwarders[each.path, each.captured["NAME"]] = parameters.index(each.captured["P"])
            handed.add((each.path, each.start))
    return forwarders, handed


def _handed_on(read: Found, forwarders: dict[tuple[Path, str], int], forwarded) -> bool:
    """Whether ``read`` names its variable by an f-string of a forwarder's
    parameters (env_secret's ``f"{name}_FILE"``), which its calls spell."""

    key = read.captured["KEY"]
    fields = re.findall(r"\{([^}!:]+)", key)
    parameters = {
        each.captured["P"]
        for each in forwarded
        if each.path == read.path and (each.path, each.captured["NAME"]) in forwarders
    }
    return key[:1] in "fF" and bool(fields) and set(fields) <= parameters


def _forwarded_reads(forwarders: dict[tuple[Path, str], int]) -> list:
    """Each call of a forwarder in its own module, read as the read it forwards to."""

    if not forwarders:
        return []
    calls = {
        f"{name}@{position}": {
            **_argument(position, "$KEY"),
            "all": [{"kind": "call", "has": {"field": "function", "regex": f"^{name}$"}}],
        }
        for (_path, name), position in forwarders.items()
    }
    modules = sorted({path for path, _name in forwarders})
    return [each for each in scan(calls, *modules) if (each.path, each.rule.partition("@")[0]) in forwarders]


def table_rows(markdown: str) -> list[tuple[str, str]]:
    """(variable, set by) for each name in the Configuration section's table."""

    section = markdown.split(f"\n{TABLE_SECTION}\n", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[0].startswith("`"):
            continue
        rows.extend((name, cells[1]) for name in re.findall(r"`([^`]+)`", cells[0]))
    return rows


def drift(read: set[str], listed: set[str]) -> dict[str, set[str]]:
    return {"read but not in the table": read - listed, "in the table but read nowhere": listed - read}


@tag("source")
class ConfigurationTableTests(SimpleTestCase):
    """Every variable HQ reads is in docs/Deployment.md's table, and nothing else is."""

    def test_the_table_lists_exactly_what_hq_reads(self):
        rows = table_rows(TABLE.read_text(encoding="utf-8"))
        listed = [name for name, _ in rows]
        read, unnamed = environment_reads(*(REPO_ROOT / root for root in HOST))

        self.assertIn("DJANGO_SECRET_KEY", read)
        self.assertEqual([f"{each.path}:{each.line} {each.text}" for each in unnamed], [])
        self.assertEqual(
            drift(set(read), set(listed)),
            {"read but not in the table": set(), "in the table but read nowhere": set()},
        )
        self.assertEqual(sorted(name for name in listed if listed.count(name) > 1), [])
        self.assertEqual({name: who for name, who in rows if who not in SET_BY}, {})
        # What host.json takes is the installer's rows, and none is a secret.
        takes = json.loads((REPO_ROOT / "controller/host/settings.json").read_text(encoding="utf-8"))
        self.assertEqual(takes, sorted(name for name, who in rows if who == "installer"))
        self.assertEqual([name for name in takes if f"{name}_FILE" in read], [])

    def test_a_variable_missing_from_the_table_or_left_in_it_fails(self):
        source = (
            "import os\n"
            "from hq.config import sandbox\n"
            "from hq.config.sandbox import DATABASE\n"
            "_NAMED = 'EXAMPLE_CONSTANT'\n"
            "IMPORTED = os.environ.get(DATABASE)\n"
            "ATTRIBUTE = os.environ.get(sandbox.RUN)\n"
            "def _picked(pick):\n"
            "    chosen = pick()\n"
            "    return os.environ.get(chosen)\n"
            "def _read(variable):\n"
            "    return os.environ.get(variable)\n"
            "SECRET = env_secret('EXAMPLE_SECRET')\n"
            "UNLISTED = os.environ.get('EXAMPLE_UNLISTED')\n"
            "FORWARDED = _read('EXAMPLE_FORWARDED')\n"
            "PRESENT = _NAMED in os.environ\n"
            "ARGUMENT = os.environ.get('usage_example')\n"
            "os.environ.setdefault('EXAMPLE_WRITTEN', '1')\n"
            "INDEXED = os.environ['EXAMPLE_INDEXED']\n"
            "os.environ['EXAMPLE_SET'] = '1'\n"
            "del os.environ['EXAMPLE_DELETED']\n"
        )
        table = (
            f"# Deployment\n\n{TABLE_SECTION}\n\n| Variable | Set by | Does |\n| :--- | :--- | :--- |\n"
            "| `EXAMPLE_SECRET`, `EXAMPLE_SECRET_FILE` | installer | a secret |\n"
            "| `EXAMPLE_INDEXED` | installer | read by its key |\n"
            "| `EXAMPLE_FORWARDED` | platform | read through a helper |\n"
            "| `EXAMPLE_CONSTANT` | development | named by a constant |\n"
            "| `SEVERINO_DATABASE_PATH`, `SEVERINO_TEST_RUN` | development | named by an imported constant |\n"
            "| `EXAMPLE_STALE` | installer | read by nothing |\n"
            "\n## Next\n\n| `EXAMPLE_ELSEWHERE` | installer | another section's table |\n"
        )

        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / "example.py"
            module.write_text(source)
            read, unnamed = environment_reads(module)
            found = drift(set(read), {name for name, _ in table_rows(table)})

        self.assertEqual(found["read but not in the table"], {"EXAMPLE_UNLISTED"})
        self.assertEqual(found["in the table but read nowhere"], {"EXAMPLE_STALE"})
        self.assertEqual([each.text for each in unnamed], ["os.environ.get(chosen)"])
