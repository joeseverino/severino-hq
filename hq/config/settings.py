"""Severino HQ settings.

Every setting HQ relies on is stated here, Django's defaults included, so no
default can move underneath it. A value comes from the environment only where
it differs per deployment or is secret, through the env_* readers below. Every
variable, and what production needs of it, is in the table in
docs/Deployment.md#configuration, which a test holds to this file.
"""

import contextlib
import os
import shlex
import sys
from importlib import import_module
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.utils.csp import CSP

from hq.config.devtools import (
    DEBUG_TOOLBAR_APP,
    DEBUG_TOOLBAR_MIDDLEWARE,
    debug_toolbar_enabled,
    scratch_account,
    without_trusted_types,
)

from . import sandbox
from .networks import TAILNET_RANGES

# The plugin registry is loaded by name: settings is imported by everything, and
# a static import here would put it inside the application's own import cycle.
installed_plugin_apps = import_module("hq.platform.application.plugins").installed_plugin_apps
host_apps = import_module("hq.platform.application.domains").host_apps

BASE_DIR = Path(__file__).resolve().parents[2]


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_bool(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    """A whole number from the environment, or the default when it is not one,
    which is always a working answer."""

    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def env_list(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.environ.get(name, "")
    items = [chunk.strip() for chunk in raw.split(",") if chunk.strip()]
    return items or (default or [])


def env_secret(name: str) -> str:
    """Load a secret from NAME_FILE, falling back to NAME for local use."""

    file_name = os.environ.get(f"{name}_FILE", "").strip()
    value = os.environ.get(name, "")
    if file_name and value:
        raise RuntimeError(f"Set only one of {name} or {name}_FILE.")
    if not file_name:
        return value
    try:
        return Path(file_name).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Could not read {name}_FILE.") from exc


# The rendered app env (shell-quoted KEY='value' lines), where hq-host mounts
# it and says so in SEVERINO_APP_ENV_PATH. Loading it here, not only in the
# entrypoint, gives it to every process in the container, `docker exec`
# sessions included. setdefault: real environment variables always win.
_APP_ENV_FILE = Path(env_str("SEVERINO_APP_ENV_PATH") or os.devnull)
if _APP_ENV_FILE.is_file():
    for _token in shlex.split(_APP_ENV_FILE.read_text(encoding="utf-8")):
        _key, _sep, _value = _token.partition("=")
        if _sep:
            os.environ.setdefault(_key, _value)


# ----- Core security -----------------------------------------------------------

# What production cannot run without. Below, the settings refuse to load
# without the signing key, and with no allowed host every request is answered
# 400, the healthcheck's included. The secret renderer refuses an application
# environment that lacks one and names it: `manage.py bridge_contract` writes
# this list into the registry it reads.
REQUIRED_APP_VARIABLES = ("DJANGO_ALLOWED_HOSTS", "DJANGO_SECRET_KEY")

DEBUG = env_bool("DJANGO_DEBUG", default=False)

# Neither the signing key nor the database is ever improvised, with DEBUG or
# without: a process that would need one is started the wrong way. The image
# names the database, the rendered app environment supplies the key, and every
# mise task that runs Django sets both.
_STARTED_WRONG = (
    "Locally, run Django through a mise task, which sets it: `mise run manage -- <command>`, "
    "or `mise run dev:scratch` and `mise run manage --scratch -- <command>` for the scratch server."
)

SECRET_KEY = env_str("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    raise ImproperlyConfigured(
        f"DJANGO_SECRET_KEY is not set; in production the rendered app environment supplies it. {_STARTED_WRONG}"
    )

ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS",
    default=["localhost", "127.0.0.1"] if DEBUG else [],
)

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])


def site_host(origins, hosts) -> str:
    """The first trusted origin's host, else the first concrete allowed host."""

    for origin in origins:
        host = urlsplit(origin).hostname or ""
        if host and "*" not in host:
            return host
    for host in hosts:
        if host and not host.startswith(".") and "*" not in host:
            return host
    return "localhost"


# The canonical name of this platform, for anything that leaves it: a printed
# page, an exported file, the host a plain-HTTP request is sent back to. Not
# taken from the request: a brief printed from a laptop names the same host as
# one printed from the server.
SEVERINO_SITE_HOST = env_str("SEVERINO_SITE_HOST") or site_host(CSRF_TRUSTED_ORIGINS, ALLOWED_HOSTS)

# Tighter defaults in production. These can be overridden via env behind a
# TLS-terminating reverse proxy on a Tailscale-only interface.
SESSION_COOKIE_SECURE = env_bool("DJANGO_SESSION_COOKIE_SECURE", default=not DEBUG)
CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", default=not DEBUG)
SESSION_COOKIE_HTTPONLY = True
# The `__Host-` prefix is a rule the *browser* enforces, and the only cookie
# hardening that survives an attacker who controls a sibling name. Secure,
# HttpOnly and SameSite all describe a cookie HQ set; none of them stop
# something at another host under this domain from setting a cookie of the same
# name that HQ then reads back as its own. A prefixed cookie may only be set
# over HTTPS, for the exact host, at path `/`, with no Domain, so a sibling
# cannot write one at all, and the ambiguity is gone rather than mitigated.
#
# Derived from the Secure flag rather than declared, because a browser silently
# refuses to store a `__Host-` cookie that is not Secure. Hard-coding the name
# would work in production and break every plain-HTTP development session, in
# the way that looks like sign-in is broken rather than like a cookie was
# rejected.
SESSION_COOKIE_NAME = "__Host-sessionid" if SESSION_COOKIE_SECURE else "sessionid"
CSRF_COOKIE_NAME = "__Host-csrftoken" if CSRF_COOKIE_SECURE else "csrftoken"
# Stated rather than inherited. Django's default is already `Lax`, and `Lax` is
# the correct answer here: `Strict` would withhold the session cookie on the
# top-level redirect back from the identity provider, which is sign-in itself.
# Written down so that reasoning is visible to the next person to consider
# tightening it, and so the connection page can report a value HQ chose.
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
# How long a signed-in session lasts. Django's default is two weeks, and the
# group allowlist in `core.oidc.verify_claims` runs at sign-in and nowhere
# else, so disabling an account or revoking a passkey would change nothing for
# a fortnight. Absolute rather than sliding: a write per request shows up in
# the flat-query budgets, and SessionRefresh below is what re-checks the
# provider.
SESSION_COOKIE_AGE = 12 * 60 * 60
CSRF_COOKIE_HTTPONLY = False  # Django needs JS access for the token header
# A stale form is answered on HQ's own refusal page, in the site's frame.
CSRF_FAILURE_VIEW = "hq.platform.core.error_views.csrf_failure"
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_REFERRER_POLICY = "same-origin"
# A year, on by default. HQ is HTTPS-only behind the proxy, and the header
# costs nothing until a browser has already reached it over TLS once.
SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 31536000)
# Subdomains included, because the guarantee is about the name and everything
# under it. Nothing is served under HQ's host, so this costs nothing today and
# forecloses a plain-HTTP sibling appearing there later.
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
# Preload stays off. It is a submission to a list baked into browsers, is slow
# to undo, and is meaningless for a name the public internet cannot resolve,
# which is deliberately true of HQ's.
SECURE_HSTS_PRELOAD = False

# HQ binds a plain HTTP port, and behind a TLS proxy that port stays reachable
# by anything that can route to the host, so the browser UI has two front
# doors: the proxied HTTPS name, and the raw port with no TLS, no HSTS, and
# none of the proxy's own source restrictions.
#
# Told that a proxy terminates TLS, HQ refuses the second one: a request
# that did not arrive as HTTPS is redirected to the canonical name. Whether it
# did is the scheme a trusted proxy's X-Forwarded-Proto named
# (hq.platform.core.network.ForwardedCaller), so no other caller can claim it. The
# healthcheck is exempt because it deliberately probes the raw port from inside
# the container's own network namespace, which is the one caller for whom plain
# HTTP is the correct request.
#
# Keyed on the proxy flag rather than on `not DEBUG`: a deployment that
# terminates TLS itself, or genuinely serves plain HTTP on a private segment,
# should not be redirected to a scheme nothing is listening on.
SECURE_SSL_REDIRECT = env_bool("DJANGO_BEHIND_TLS_PROXY")
SECURE_SSL_HOST = SEVERINO_SITE_HOST if SECURE_SSL_REDIRECT else None
SECURE_REDIRECT_EXEMPT = [r"^health/"]

# W008 fires only where the redirect is genuinely off: a deployment with no
# TLS proxy in front of it, which is development. Silenced conditionally rather
# than always, so `check --deploy --fail-level WARNING` still has an opinion
# about the production posture instead of being told not to look. W021 asks
# for preload, which is off by decision (above).
SILENCED_SYSTEM_CHECKS = ["security.W021"] + ([] if SECURE_SSL_REDIRECT else ["security.W008"])

# Where the browser sends a policy violation. One path, named once, because the
# policy references it and the URLconf has to route it.
SEVERINO_CSP_REPORT_PATH = "/csp-report/"
# What happens when a request reaches for a network, a process or a timer
# (hq.platform.core.outbound): "refuse" raises before the call leaves; "report"
# logs it as outbound.in_request and lets it go, for a composition whose
# extensions have not yet moved such work to a job.
SEVERINO_OUTBOUND_IN_REQUEST = "refuse"

# Django owns the browser security boundary. A script runs only when HQ
# rendered its tag: each carries the response's nonce (file_rules), and
# 'strict-dynamic' makes the nonce, and scripts a nonced one adds, all a CSP3
# browser trusts, so a same-origin file cannot run as script just by being
# here. 'self' is for a browser without 'strict-dynamic'. A response that took
# no nonce drops the sentinel (django.utils.csp.build_policy) and so permits no
# script, which is right: it renders no script tag.
# https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/script-src
# https://web.dev/articles/strict-csp
# Objects and framing are disabled outright.
# A style element comes only from HQ's own sheets. Attributes stay allowed
# while WebKit reports one for every <select> (playwright#43617); test_rendered
# and the template contract keep HQ's out.
#
# `require-trusted-types-for` is the one directive here that is not about where
# content may come from. Every other line describes an origin; this one removes
# a class of bug. With it, assigning a string to `innerHTML`, `outerHTML`,
# `srcdoc` or a script URL (or handing one to `DOMParser`) throws instead of
# parsing, so a DOM-based cross-site scripting sink cannot execute even if one
# is introduced.
#
# `trusted-types` names exactly one policy and does not permit duplicates. HQ's
# progressive enhancement is server-rendered HTML swapped in, so one place does
# have to turn a response body into markup; `hq-fragment` in `static/js/fragment.js`
# is that place and the only one. Because the name is taken and cannot be
# claimed twice, script that gets onto the page cannot create a policy of its
# own to reach a sink with, which is the property that makes a single
# audited sink worth more than a blanket ban nobody could satisfy.
SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.NONCE, CSP.STRICT_DYNAMIC, CSP.SELF],
    "style-src-elem": [CSP.SELF],
    "style-src-attr": [CSP.UNSAFE_INLINE],
    "img-src": [CSP.SELF, "data:"],
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF],
    "object-src": [CSP.NONE],
    "base-uri": [CSP.SELF],
    "form-action": [CSP.SELF],
    "frame-ancestors": [CSP.NONE],
    "require-trusted-types-for": ["'script'"],
    "trusted-types": ["hq-fragment"],
    # Both spellings. `report-to` is the current one and needs the
    # Reporting-Endpoints header that `core.middleware` sends; `report-uri` is
    # deprecated and is what most browsers still act on. A policy nobody
    # reports on is a policy nobody knows is being probed.
    "report-to": ["csp"],
    "report-uri": [SEVERINO_CSP_REPORT_PATH],
}

# ----- Who may reach HQ at all ------------------------------------------------

# HQ answers the networks below and refuses anything else before
# authentication runs. Both lists are overridable for a deployment whose
# network does not look like this one.
SEVERINO_ENFORCE_TRUSTED_NETWORK = True
# The tailnet and loopback, and nothing else.
#
# Not the private LAN ranges: a home LAN is not a trust boundary. It holds a
# television, a printer, whatever a guest joined.
#
# The tailnet is the boundary this deployment actually maintains (every peer
# on it is an enrolled device with a key and a policy) so it is the one HQ
# states. Loopback stays because the container healthcheck probes it from
# inside its own network namespace, and a reverse proxy on the same host
# reaches HQ there.
#
# Spelled out as the default rather than left to configuration, so a deployment
# that sets nothing is closed to everything but its VPN. A deployment whose
# network genuinely is the boundary adds its ranges explicitly, so opening
# one is a decision rather than a default.
SEVERINO_TRUSTED_NETWORKS = env_list(
    "SEVERINO_TRUSTED_NETWORKS",
    default=[
        "127.0.0.0/8",
        "::1/128",
        *TAILNET_RANGES,
    ],
)
# Whose `X-Forwarded-For` HQ believes. Narrower than the networks above on
# purpose: this is not "who may connect", it is "who may *name someone else*",
# which is a far stronger claim to accept. The TLS proxy is on the LAN; a
# tailnet peer is a client, not infrastructure, and must not be able to
# nominate the address HQ judges it by.
#
# Loopback only by default, because the paragraph above is the rule and
# trusting the private ranges would be an exception that swallows it. HQ binds the host's
# network namespace, so any peer on the LAN or tailnet can reach the port
# directly and, if trusted, name whatever address it likes. That address is
# written into the audit log as the source of a failed sign-in and read back
# out by the throttle, so trusting a range corrupts the evidence and the gate
# that reads it, together and invisibly.
#
# A deployment behind a proxy names that proxy explicitly.
SEVERINO_TRUSTED_PROXIES = env_list(
    "SEVERINO_TRUSTED_PROXIES",
    default=["127.0.0.0/8", "::1/128"],
)

# Sign-in throttling for the break-glass password path. Read back out of the
# audit log by `core.throttle`; see that module for why there is no counter.
SEVERINO_LOGIN_MAX_ATTEMPTS = 5
SEVERINO_LOGIN_WINDOW_SECONDS = 900

# ----- Apps --------------------------------------------------------------------

INSTALLED_APPS = [
    # No ``django.contrib.admin``: every write goes through the capability
    # policy, and the admin is a write path that policy does not see.
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Django's own form and widget templates, for the renderer below.
    "django.forms",
    "mozilla_django_oidc",
    # Severino HQ: the machinery, then every app a host domain declares in
    # application/domains.py, then the extensions.
    "hq.platform.core",
    *host_apps(),
    "hq.platform.search_index",
    "hq.platform.api",
    *installed_plugin_apps(),
]

MIDDLEWARE = [
    # Before everything. An address that may not talk to HQ should not reach
    # the session store, the login form, or the audit log.
    "hq.platform.core.network.TrustedNetworkMiddleware",
    "hq.platform.core.middleware.RequestContextMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # After authentication, because the flag is read off the signed-in
    # operator's session, and around the view rather than the template, because
    # every number is decided before a template sees it.
    "hq.platform.core.middleware.DemoModeMiddleware",
    "hq.platform.core.middleware.LoginRequiredMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "hq.platform.core.middleware.ProjectionMiddleware",
]

ROOT_URLCONF = "hq.config.urls"

# Whether a rendered template is reused rather than re-read from disk. Left
# implicit, Django always wraps the loaders in the cached loader, whatever DEBUG
# says, and only runserver's autoreloader clears it. Explicit loaders make
# caching a switch of its own, on by default only with DEBUG off; there the
# development server restarts on a template edit (tools/dev/dev.sh).
TEMPLATE_CACHE = env_bool("DJANGO_TEMPLATE_CACHE", default=not DEBUG)

_TEMPLATE_LOADERS = [
    "hq.platform.core.template_engine.FilesystemLoader",
    "hq.platform.core.template_engine.AppDirectoriesLoader",
]

TEMPLATES = [
    {
        # Django's, without the filters and tag that write a moment in a
        # template's own words: a page shows one through ``when``. Its loaders
        # refuse a shape a shared part draws, written by hand.
        "BACKEND": "hq.platform.core.template_engine.Templates",
        # The alias Django's own backend would have, which code asks engines for.
        "NAME": "django",
        "DIRS": [BASE_DIR / "templates"],
        # Loaders are listed explicitly, so APP_DIRS must be off: Django refuses
        # a configuration that sets both, since AppDirectoriesLoader above is
        # what APP_DIRS is shorthand for.
        "APP_DIRS": False,
        "OPTIONS": {
            "loaders": (
                [("hq.platform.core.template_engine.CachedLoader", _TEMPLATE_LOADERS)]
                if TEMPLATE_CACHE
                else _TEMPLATE_LOADERS
            ),
            "context_processors": [
                "django.template.context_processors.request",
                "django.template.context_processors.csp",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "hq.platform.core.context_processors.site",
                "hq.platform.core.context_processors.nav",
                "hq.platform.core.context_processors.auth_config",
                "hq.platform.core.context_processors.connection",
                "hq.platform.core.context_processors.agent_access",
                "hq.platform.core.context_processors.appearance",
            ],
            "builtins": [
                "hq.platform.core.templatetags.value_tags",
                "hq.platform.core.templatetags.frame_tags",
                "hq.platform.core.templatetags.action_tags",
                "hq.platform.core.templatetags.table_tags",
                "hq.platform.core.templatetags.history_tags",
                "hq.platform.core.templatetags.write_tags",
                "hq.platform.core.templatetags.status_tags",
                "hq.platform.core.templatetags.part_tags",
                "hq.platform.core.templatetags.command_tags",
                "hq.platform.core.templatetags.change_tags",
                "hq.platform.core.templatetags.notice_tags",
                "hq.platform.core.templatetags.filter_tags",
                "hq.platform.core.templatetags.facts_tags",
                "hq.platform.core.templatetags.list_tags",
                "hq.platform.core.templatetags.layout_tags",
                "hq.platform.core.templatetags.label_tags",
                "hq.platform.core.templatetags.switch_tags",
                "hq.platform.core.templatetags.select_tags",
                "hq.platform.core.templatetags.ladder_tags",
                "hq.platform.core.templatetags.run_tags",
                "hq.platform.core.templatetags.nav_tags",
            ],
        },
    },
]

# Forms render through the template loaders, so templates/django/forms/ holds
# HQ's field markup and every {{ form }} or {{ field.as_field_group }} wears it.
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"

WSGI_APPLICATION = "hq.config.wsgi.application"


# ----- Caches ------------------------------------------------------------------

CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    # What the estate pages derive, keyed by the revisions of the tables each
    # fact reads (hq.platform.application.derivations). In the database, so
    # every process sees one copy and a value stored inside a transaction
    # commits or rolls back with the rows and revisions it was derived from.
    "derived": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "hq_derived",
        "TIMEOUT": 24 * 60 * 60,
        # A value is pickled, and the table outlives the process, so it is
        # served only to the code that stored it: every key starts with the
        # identity of the host and extensions this process runs.
        "KEY_PREFIX": import_module("hq.platform.application.code_identity").booted_code(),
        # A fact is stored once per revision it was derived at, and an old
        # revision is never asked for again: a small table, culled by halves.
        "OPTIONS": {"MAX_ENTRIES": 120, "CULL_FREQUENCY": 2},
    },
}

# ----- Database ----------------------------------------------------------------

RUNNING_TESTS = sys.argv[1:2] == ["test"]
_DATABASE_PATH = env_str("SEVERINO_DATABASE_PATH").strip()
_SANDBOXED = RUNNING_TESTS or bool(env_str(sandbox.RUN)) or (not _DATABASE_PATH and env_bool("SEVERINO_SANDBOX"))
if _SANDBOXED:
    # Before the test database is named, so it and everything a test, a gate or
    # a process they start makes in the temporary directory are in the run's
    # own, with a database there when none is named (config/sandbox.py).
    _DATABASE_PATH = sandbox.isolate(_DATABASE_PATH)
if not _DATABASE_PATH:
    raise ImproperlyConfigured(f"SEVERINO_DATABASE_PATH is not set; the image sets it. {_STARTED_WRONG}")

DATABASES: dict[str, dict[str, Any]] = {
    "default": {
        "ENGINE": "hq.platform.core.sqlite",
        "NAME": _DATABASE_PATH,
        "OPTIONS": {
            # No foreign_keys pragma: Django turns it on for every connection.
            # WAL lets readers carry on through a write; it persists in the
            # file, so on a WAL file the pragma changes nothing. synchronous=FULL
            # so a power cut cannot undo a save HQ already reported; NORMAL in
            # WAL mode can lose the last commits, and HQ commits too rarely for
            # the wait to matter. temp_store=MEMORY: HQ's sorts are small.
            "init_command": "PRAGMA journal_mode=WAL;PRAGMA synchronous=FULL;PRAGMA temp_store=MEMORY;",
            "transaction_mode": "IMMEDIATE",
            # How long a writer waits for another writer before giving up.
            # WAL lets readers carry on through a write, but writers are still
            # one at a time, and a job importing an archive holds the write
            # lock in bursts while somebody is browsing the site. The default
            # is five seconds and then a 500 on an unrelated page; waiting is
            # the correct behavior, since the other writer is about to finish.
            "timeout": 30,
        },
        "TEST": {
            # A file, not the in-memory database Django would otherwise use.
            # In-memory SQLite shares connections through a cache whose
            # locking is not WAL's, so a background job writing during a test
            # fails with "database table is locked": an error production
            # cannot produce. A file gives the suite the same journal mode,
            # lock and timeout as the running host, for a couple of seconds.
            #
            # In the run's temporary directory rather than beside the real database:
            # `data/` is a mounted volume in production and does not exist in
            # the composed image, where the suite runs as its own admission
            # gate. Only being a file matters, not where the file is.
            #
            # Each run has a directory of its own, so two suites on one machine
            # (two worktrees' gates, or `mise run fast` beside `mise run
            # check`) never share the file and fail each other with a locked
            # table. Django's parallel workers suffix this name per worker.
            "NAME": env_str("SEVERINO_TEST_DATABASE_PATH", sandbox.database_path()),
        },
    }
}

# Django's own runner, plus a WAL checkpoint before it clones the test database
# for parallel workers. See core/file_clones.py for why that is necessary.
TEST_RUNNER = "hq.platform.core.test_runner.SeverinoTestRunner"

# Under test, a warning from this codebase and any leaked resource fail the run.
# Here rather than in the runner because settings are what every parallel
# worker imports on start. See config/warning_policy.py.
# Whether a list read raises on a relation or deferred field it did not fetch
# (see ``application.projection.guarded``). On where a developer sees it.
SEVERINO_STRICT_FETCH = DEBUG or RUNNING_TESTS
# Whether a template printing a value that is neither text nor a number raises
# (see ``application.printable``), and an age copied into text a derivation
# keeps (``moments.Fresh``); elsewhere each is shown as it is and logged.
SEVERINO_STRICT_PRINT = DEBUG or RUNNING_TESTS
if RUNNING_TESTS:
    from hq.config.warning_policy import enforce as _enforce_warning_policy

    _enforce_warning_policy(BASE_DIR)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ----- Auth --------------------------------------------------------------------

PASSWORD_HASHERS = ["hq.platform.core.hashers.Argon2PasswordHasher"]
if RUNNING_TESTS:
    # Django's own advice for a suite: a fast hasher first, since Argon2 is slow
    # and memory-hard by design and each test worker keeps what it took. Argon2
    # stays after it, so an argon2 hash a test stores still verifies;
    # test_password_hashing holds production's list.
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher", *PASSWORD_HASHERS]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
# The marker matters. Without it, signing out under SSO-only redirects
# straight back into a still-valid Pocket ID session and signs the operator
# back in: a sign-out button that visibly does nothing.
LOGOUT_REDIRECT_URL = f"{LOGIN_URL}?signed_out=1"

# The commit this build is, and the repository it came from: stamped into the
# image by CI (and set from the checkout by the dev stack). Empty for a build
# that did not say, which HQ reports as unknown rather than guessing.
SEVERINO_HQ_SOURCE = env_str("SEVERINO_HQ_SOURCE").rstrip("/")
SEVERINO_HQ_REVISION = env_str("SEVERINO_HQ_REVISION")
# HQ's own cgroup in its container's namespace, whose memory peak a release keeps.
SEVERINO_CGROUP_DIR = "/sys/fs/cgroup"

# Pocket ID / OIDC SSO is how a person signs in.
SEVERINO_OIDC_ENABLED = env_bool("SEVERINO_OIDC_ENABLED")

# Re-check a live session against Pocket ID once its ID token ages out, which
# is what makes revoking somebody there take effect here. Inserted rather than
# declared inline because the flag is read below the middleware list.
if SEVERINO_OIDC_ENABLED:
    MIDDLEWARE.insert(
        MIDDLEWARE.index("django.contrib.auth.middleware.AuthenticationMiddleware") + 1,
        "hq.platform.core.oidc.HQSessionRefresh",
    )
OIDC_RENEW_ID_TOKEN_EXPIRY_SECONDS = 15 * 60

# The password form exists only where SSO does not.
#
# Derived rather than configured, because the two set independently is how a
# deployment ends up with single sign-on and a password door open beside it.
#
# With this off there is no password to guess, so brute force and credential
# stuffing stop being reachable rather than being rate-limited. Pocket ID holds
# the only credential, where the passkey, the MFA policy and revocation already
# live.
#
# The override is the break-glass path for the day SSO itself is what is
# broken: set it, restart, and the form is back. Deliberate, and it lands in
# the audit log the moment it is used.
SEVERINO_PASSWORD_LOGIN_ENABLED = env_bool("SEVERINO_PASSWORD_LOGIN_ENABLED", default=not SEVERINO_OIDC_ENABLED)

# The backend is removed, not merely unused: the guarantee has to hold for
# any caller of `authenticate()`, not only for the login view.
AUTHENTICATION_BACKENDS = ["hq.platform.core.oidc.HQOIDCAuthenticationBackend"] + (
    ["django.contrib.auth.backends.ModelBackend"] if SEVERINO_PASSWORD_LOGIN_ENABLED else []
)

# "advanced" lists each unmet check of HQ's standard in Needs you
# (docs/Posture.md). Any other value refuses to start.
SEVERINO_POSTURE = env_str("SEVERINO_POSTURE").strip()
if SEVERINO_POSTURE not in {"", "advanced"}:
    raise RuntimeError('SEVERINO_POSTURE must be "advanced" or unset.')

# Who may sign in, and the role each holds (application.roles): a group the
# identity provider names, written `group=role`, and a verified address, its
# role `viewer` unless the entry names one. A person several entries name holds
# the highest role among them.
_roles = import_module("hq.platform.application.roles")
SEVERINO_OIDC_ROLE_GROUPS = _roles.parse(env_list("SEVERINO_OIDC_ROLE_GROUPS"), setting="SEVERINO_OIDC_ROLE_GROUPS")
SEVERINO_OIDC_ALLOWED_EMAILS = _roles.parse(
    (entry.lower() for entry in env_list("SEVERINO_OIDC_ALLOWED_EMAILS")),
    setting="SEVERINO_OIDC_ALLOWED_EMAILS",
    default=import_module("hq.platform.application.role_choices").Role.VIEWER,
)

# Empty rejects every token: no issuer matches it.
OIDC_ISSUER = env_str("SEVERINO_OIDC_ISSUER").rstrip("/")
OIDC_RP_CLIENT_ID = env_str("SEVERINO_OIDC_CLIENT_ID")
# HQ's client proves itself with a key of its own, never a secret
# (core.sign_in_key): kept in the database's directory, which the web
# process alone writes, and made there at first need.
OIDC_RP_CLIENT_KEY_PATH = Path(_DATABASE_PATH).parent / "sign-in-key.pem"
# What holds that key: `file`, or `tpm:` and the host signer's socket, which
# hq-host run-web always sets from the host's configuration
# (core.sign_in_key.holder). Unset keeps the file only on a development
# server or in a sandboxed run; anywhere else it is no choice, and HQ does not
# start (hq.E114), so a host that holds the key in its TPM is never served
# from a file instead.
SEVERINO_CLIENT_KEY = env_str("SEVERINO_CLIENT_KEY", "file" if _SANDBOXED or env_str("HQ_DEV_PROFILE") else "")
# `email` on every deployment: a verified address is the one claim that
# introduces a person to an account HQ already holds (core.oidc), and the one
# an email allowlist matches.
OIDC_RP_SCOPES = "openid profile email groups"
OIDC_RP_SIGN_ALGO = "RS256"
OIDC_OP_AUTHORIZATION_ENDPOINT = f"{OIDC_ISSUER}/authorize"
OIDC_OP_TOKEN_ENDPOINT = f"{OIDC_ISSUER}/api/oidc/token"
OIDC_OP_USER_ENDPOINT = f"{OIDC_ISSUER}/api/oidc/userinfo"
OIDC_OP_JWKS_ENDPOINT = f"{OIDC_ISSUER}/.well-known/jwks.json"
OIDC_OP_LOGOUT_ENDPOINT = f"{OIDC_ISSUER}/api/oidc/end-session"
# Sign out ends the provider's session too, from the ID token the sign-in kept.
OIDC_OP_LOGOUT_URL_METHOD = "hq.platform.core.oidc_end_session.end_session_url"

# A form submitted after its session has expired is redirected on to sign in at
# the provider, and form-action governs every redirect a submission follows.
# The one origin added is the configured identity provider's, read from its
# authorization endpoint; with no provider, forms reach HQ alone.
_sign_in = urlsplit(OIDC_OP_AUTHORIZATION_ENDPOINT)
if _sign_in.scheme in {"http", "https"} and _sign_in.netloc:
    SECURE_CSP["form-action"] = [CSP.SELF, f"{_sign_in.scheme}://{_sign_in.netloc}"]

OIDC_CREATE_USER = env_bool("SEVERINO_OIDC_CREATE_USER", default=True)
# Where a sign-in that did not finish lands: the login page, told to stop and
# say why rather than going straight back to the provider in a loop.
LOGIN_REDIRECT_URL_FAILURE = f"{LOGIN_URL}?sso_failed=1"
OIDC_USE_PKCE = True
# Signing in waits on the provider, and nothing waits without a bound: every
# call the exchange makes (token, keys, userinfo) gives up after this long.
OIDC_TIMEOUT = 10
OIDC_STORE_ACCESS_TOKEN = False
# Kept in the session as the end-session request's `id_token_hint`; HQ takes
# no ID token as a credential (docs/Security.md, "Sign out").
OIDC_STORE_ID_TOKEN = True
OIDC_AUTHENTICATION_CALLBACK_URL = "oidc_authentication_callback"
OIDC_CALLBACK_CLASS = "hq.platform.core.oidc_views.HQCallbackView"

# Machine-client API. HQ verifies access tokens Pocket ID issued for this
# resource and mints no credential of its own, so there is nothing to revoke
# here: revocation is done on the client in Pocket ID.
#
# Empty disables the surface fail-closed, and must: without a resource to check
# `aud` against, a token minted for any other API on the same issuer would
# verify here on signature alone.
#
# Pocket ID stores an API's resource without a trailing slash, so it is spelled
# that way here, the one way the declaration, its lookup and `aud` compare it.
SEVERINO_API_RESOURCE = env_str("SEVERINO_API_RESOURCE").rstrip("/")
# Clock skew allowance between the phone, Pocket ID and HQ. Small on purpose:
# the tokens are short-lived, and a generous window is a longer replay window.
SEVERINO_API_LEEWAY_SECONDS = 30
# A retry key represents one machine request for this long. The record is
# durable because a process restart is exactly when an in-memory replay cache
# would fail the client that needs it.
SEVERINO_API_IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60

# The public half of the controller's sealing key, root's file that hq-host
# binds read-only: what HQ seals with it only the controller opens, such as the
# private key of an internally signed certificate that has to reach a proxy.
# Unset, HQ refuses to hold a secret rather than storing it in the clear; see
# core.secrets.
SEVERINO_SEAL_PUBLIC_KEY = env_secret("SEVERINO_SEAL_PUBLIC_KEY")

# Private MCP endpoint, enforced by the ASGI boundary. Callers authenticate with
# an access token from the identity provider (SEVERINO_API_RESOURCE and the
# issuer settings); without that, or with no allowed hosts, MCP is off.
SEVERINO_MCP_ALLOWED_HOSTS = env_list("SEVERINO_MCP_ALLOWED_HOSTS")
SEVERINO_MCP_ALLOWED_NETWORKS = env_list(
    "SEVERINO_MCP_ALLOWED_NETWORKS",
    default=list(TAILNET_RANGES),
)
SEVERINO_MCP_ALLOWED_ORIGINS = env_list("SEVERINO_MCP_ALLOWED_ORIGINS")
# How much one agent may ask, on /mcp/ and the machine API alike
# (application.agent_limits): calls at once, its own and every agent's
# together, and a rate with the burst it may spend at once. An agent past one
# is answered "later" and nothing it asked runs.
SEVERINO_AGENT_CALLS_AT_ONCE = 4
SEVERINO_AGENT_CALLS_AT_ONCE_OVERALL = 8
# One agent's open listen streams (subscriptions/listen) at once. Claude Code
# holds one for each connection, and every session on a machine signs in as
# the same client, so this is the sessions one machine runs at once, with
# room; it keeps one agent from taking every stream the server holds.
SEVERINO_AGENT_STREAMS_AT_ONCE = 16
# Under test one example agent makes every test's calls in seconds; the tests
# of the rate set their own.
SEVERINO_AGENT_CALLS_PER_MINUTE = 10**9 if RUNNING_TESTS else 120
SEVERINO_AGENT_CALL_BURST = 30
# How long an MCP tool call is waited for before the agent is told it ran too
# long. Its thread cannot be stopped and runs on, holding its call at once.
SEVERINO_AGENT_CALL_TIMEOUT_SECONDS = 60
# Whether HQ may queue a repair for a finding on its own. Off by default: the
# first release of anything that acts unattended should be watched proposing
# before it is trusted acting. Even on, it only ever queues: the controller
# still pulls and claims, so no provider credential nears the web process.
SEVERINO_FINDINGS_AUTO_REMEDY = env_bool("SEVERINO_FINDINGS_AUTO_REMEDY")
# How long a change held for a person's approval stands before it lapses. A day:
# the person it waits for sleeps, and a request still clickable a month later is
# a change nobody is looking at any more being applied on an old decision.
SEVERINO_APPROVAL_WINDOW_HOURS = 24
SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS = env_bool("SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS")


# ----- Controller cadence ------------------------------------------------------
#
# Applying queued work and sweeping what the providers hold run on different
# clocks. The first happens when the doorbell rings; the second is due when HQ
# says it is, and HQ says so less often when nobody is looking. See
# `application/cadence.py`.

# How stale the estate may look while somebody is using HQ. This is the number
# that decides whether the board is worth trusting at a glance.
#
# Longer than a sweep takes, or the controller never rests: one sweep is due
# again before the last has finished, and every run is a sweep.
SEVERINO_SWEEP_INTERVAL_ACTIVE_SECONDS = 300
# And while nobody is. Every sweep costs a call to each provider, and nothing
# reads the answer until somebody opens a page.
SEVERINO_SWEEP_INTERVAL_IDLE_SECONDS = 12 * 60 * 60
# How long after a request HQ still counts as in use. Long enough to cover
# reading a page and acting on it without the tab being open throughout.
SEVERINO_ACTIVE_WINDOW_SECONDS = 900
# Days routine machine audit events (core.audit.ROUTINE_EVENTS) are kept.
# Everything else in the audit log is kept indefinitely.
SEVERINO_AUDIT_ROUTINE_DAYS = 30
# How often each source's SSH reachability is probed.
SEVERINO_SSH_PROBE_INTERVAL_SECONDS = 60 * 60
# How long a requested read stands before HQ stops forcing it.
SEVERINO_READ_REQUEST_SECONDS = 15 * 60
# How often each source's arrival is written to HQ's request-path reading, per
# process. Every request is counted in memory; 0 records nothing. Nothing under
# test, so no test's query count depends on which request came first; the
# tests of arrivals set their own.
SEVERINO_REQUEST_PATH_SECONDS = 0 if RUNNING_TESTS else 300
# Where HQ rings the controller, somewhere the host can watch; beside the
# database when unset.
SEVERINO_CONTROLLER_DOORBELL = env_str("SEVERINO_CONTROLLER_DOORBELL")
# The Unix socket the controller bridge is served on, in a directory only this
# account can enter. Unset, the process serves no bridge; set, it serves one or
# does not start.
SEVERINO_BRIDGE_SOCKET = env_str("SEVERINO_BRIDGE_SOCKET")
# HQ's playbook worker's own bridge socket, in a directory of its own, served
# under the same rules and holding only its claim, renewal and report.
SEVERINO_AUTOMATION_BRIDGE_SOCKET = env_str("SEVERINO_AUTOMATION_BRIDGE_SOCKET")
# The event readers' bridge socket (the listener's and the Docker watcher's),
# in a directory of its own, served under the same rules and holding only the
# events action.
SEVERINO_EVENTS_BRIDGE_SOCKET = env_str("SEVERINO_EVENTS_BRIDGE_SOCKET")
# tailscaled's LocalAPI socket, which places each agent call on the tailnet
# device that sent it (hq.platform.application.tailscaled). Its presence is
# what says the deployment has a tailnet: absent, as on a developer's machine,
# a call is placed on no device and its client is the finest unit HQ answers
# for. Empty turns the read off.
# Set by the host that runs HQ (hq-host run-web, on a host with tailscale);
# empty is a deployment with no tailnet, which is what dev and the test
# command are, whatever the machine running them has.
SEVERINO_TAILSCALED_SOCKET = env_str("SEVERINO_TAILSCALED_SOCKET", "")

# Extra dashboard links, as a JSON list of {label, sub, href}. One deployment's
# status page is a fact about that deployment; the consoles HQ can reach are
# derived from the connections a controller reported and need no entry here.
SEVERINO_DASHBOARD_LINKS = env_str("SEVERINO_DASHBOARD_LINKS")
# ----- I18N --------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = env_str("DJANGO_TIME_ZONE", "America/Chicago")
USE_I18N = True
USE_TZ = True

# Dates and times as the operator reads them, in one module rather than
# DATE_FORMAT: Django always localizes, a locale's own formats take precedence
# over those settings, and a FORMAT_MODULE_PATH module is read ahead of the
# locale's.
FORMAT_MODULE_PATH = ["hq.config.formats"]


# ----- Static & media ----------------------------------------------------------

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = Path(env_str("DJANGO_STATIC_ROOT", str(BASE_DIR / "var" / "static")))
# The Design page's gallery of every shared part, which the image build writes
# once (hq.platform.core.design_gallery) where its ENV names, so production
# reads a file rather than importing the test code that draws it. Unset, as in
# a checkout, the server draws it from the catalog it runs on each request.
SEVERINO_DESIGN_GALLERY = Path(_gallery) if (_gallery := env_str("SEVERINO_DESIGN_GALLERY")) else None

# /static/ has one server, the ASGI mount in hq.config.asgi (core.static), and
# one collected tree: the image build runs collectstatic, so STATIC_ROOT is
# part of the image, read-only, and a container start collects nothing.
#
# STATIC_LIVE serves from the source trees instead, uncached, so an edited
# stylesheet shows on the next reload. A deployment check (hq.E110) refuses it
# with DEBUG off; a local dev server may run it with DEBUG off. Off by default:
# a served request should not search the filesystem.
STATIC_LIVE = env_bool("DJANGO_WHITENOISE_AUTOREFRESH", default=DEBUG)

# Collected assets are named by their content (css/app.3f2a1b9c0d4e.css), so
# core.static can cache them forever, and each has a brotli copy beside it
# (core.static.COPIES), so nothing is compressed while serving. Live serving keeps plain names: the
# source trees it reads have no hashed copies, and it sends no-cache anyway.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if STATIC_LIVE
        else "hq.platform.core.static.HashedStaticStorage",
        # Public by nature and collected by root into the image, so readable
        # by the account that serves them: not the private mode uploads get.
        "OPTIONS": {"file_permissions_mode": 0o644, "directory_permissions_mode": 0o755},
    },
}

# Every reference goes through the manifest, so nothing asks for the unhashed
# originals.
WHITENOISE_KEEP_ONLY_HASHED_FILES = True

# Media (uploaded receipts) lives OUTSIDE the app code in production.
# Receipt files are served only through an auth-protected view, never via MEDIA_URL.
MEDIA_ROOT = Path(env_str("SEVERINO_MEDIA_ROOT", str(BASE_DIR / "var" / "media")))
MEDIA_URL = "/_internal-media/"  # not actually exposed; receipts use protected view

EXPORTS_ROOT = Path(env_str("SEVERINO_EXPORTS_ROOT", str(BASE_DIR / "var" / "exports")))

# Upload guardrails. A body other than a file is held to Django's own limit,
# and a call's to its capability's (``uploads.call_body``).
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
FILE_UPLOAD_PERMISSIONS = 0o640


# ----- Logging -----------------------------------------------------------------

SEVERINO_LOG_LEVEL = env_str("SEVERINO_LOG_LEVEL", "INFO").upper()
if SEVERINO_LOG_LEVEL not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
    raise RuntimeError("SEVERINO_LOG_LEVEL must be a standard Python log level.")
# What the loggers pass on: an error always, so each is kept however little the console prints.
_LOGGED_LEVEL = "ERROR" if SEVERINO_LOG_LEVEL == "CRITICAL" else SEVERINO_LOG_LEVEL

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "hq.platform.core.log_lines.LineFormatter"}},
    "handlers": {
        # The level is the handler's as well as the root's, so a logger that
        # keeps a level of its own below it still prints nothing quieter.
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "level": SEVERINO_LOG_LEVEL,
        },
        # Each error a request logs with its traceback, kept in HQ by its request id.
        "server_errors": {"()": "hq.platform.core.server_errors.ServerErrorHandler"},
    },
    "root": {"handlers": ["console", "server_errors"], "level": _LOGGED_LEVEL},
    # Every logger takes the root's level but Django's, which its own
    # default logging sets to INFO.
    "loggers": {"django": {"level": _LOGGED_LEVEL}},
}


# ----- App-specific ------------------------------------------------------------

SEVERINO_SITE_NAME = env_str("SEVERINO_SITE_NAME", "Severino HQ")
# True only for a saved copy of HQ's pages (the public demo): what a page says
# about the reader's connection then describes the visit the copy was rendered
# for. Set in code by demo/build.py, never from the environment, so a live HQ
# cannot be switched into it.
SEVERINO_RENDERED_COPY = False
# The month the fiscal year starts, for the dashboard's expense window.
SEVERINO_FISCAL_YEAR_START_MONTH = 1

# Public DNS and reverse-DNS lookups. The one question HQ cannot answer from
# the inside: a resolver on this network follows the internal rewrites and
# reports the opposite of what the public internet sees.
#
# Unauthenticated by design: no credential of HQ's travels with a lookup,
# which is what makes it acceptable for the web process to make the call
# rather than routing it through the controller. A blank endpoint disables
# every lookup surface fail-closed.
SEVERINO_LOOKUP_ENDPOINT = "https://dns-lookup.com"
# Short on purpose. This runs in the request path of a page an operator is
# waiting on, and a lookup that has not answered in a few seconds is one the
# page should report as unavailable rather than keep waiting for.
SEVERINO_LOOKUP_TIMEOUT_SECONDS = 6
# Who holds an address, read from the registries that allocated it rather than
# from anyone's copy of them. `rdap.org` is the bootstrap service: it redirects
# to whichever regional registry actually holds the block.
SEVERINO_RDAP_ENDPOINT = "https://rdap.org"

# Which D1 database is the contact inbox, when the controller finds the
# contact table in more than one. Not a credential: the controller reads and
# writes the inbox through its cloudflare_api connection.
CLOUDFLARE_D1_DATABASE_NAME = env_str("CLOUDFLARE_D1_DATABASE_NAME")


# Ensure the directories HQ depends on exist at startup.
for _d in (
    Path(DATABASES["default"]["NAME"]).parent,
    MEDIA_ROOT,
    EXPORTS_ROOT,
    STATIC_ROOT,
):
    # Don't crash at import time on a read-only filesystem; the user will see
    # a clear error from Django when the resource is actually accessed.
    with contextlib.suppress(OSError):
        _d.mkdir(parents=True, exist_ok=True)

# ----- Content index (the public site's published-writeups pull) --------------
# HQ reflects what is live on the public site, mirroring the GitHub refresh:
# fetch an already-public JSON index over HTTP, gated by a Cloudflare Access
# service token. See content/content_sync.py.
# Unset turns the sync off. The project is the one whose public URL serves the
# index, unless named here.
CONTENT_INDEX_URL = env_str("CONTENT_INDEX_URL")
CONTENT_INDEX_PROJECT_SLUG = env_str("CONTENT_INDEX_PROJECT_SLUG")
CF_ACCESS_CLIENT_ID = env_secret("CF_ACCESS_CLIENT_ID")
CF_ACCESS_CLIENT_SECRET = env_secret("CF_ACCESS_CLIENT_SECRET")


# ----- Development only: Django Debug Toolbar ---------------------------------

# See config/devtools.py. Installed from the dev dependency group, which the image
# never installs; enabled only with DEBUG on and the flag set, outside the suite.
SEVERINO_DEBUG_TOOLBAR = debug_toolbar_enabled(
    debug=DEBUG, requested=env_bool("SEVERINO_DEBUG_TOOLBAR"), testing=RUNNING_TESTS
)
if SEVERINO_DEBUG_TOOLBAR:
    INSTALLED_APPS.append(DEBUG_TOOLBAR_APP)
    # Inside the policy middleware, so the nonce on the toolbar's scripts is the
    # one the header states.
    MIDDLEWARE.insert(
        MIDDLEWARE.index("django.middleware.csp.ContentSecurityPolicyMiddleware") + 1,
        DEBUG_TOOLBAR_MIDDLEWARE,
    )
    SECURE_CSP = without_trusted_types(SECURE_CSP)
# Who sees the toolbar: loopback, unless a developer behind a proxy names more.
# Empty, Django's default, whenever it is off.
INTERNAL_IPS = env_list("SEVERINO_DEBUG_TOOLBAR_IPS", ["127.0.0.1", "::1"]) if SEVERINO_DEBUG_TOOLBAR else []

# The throwaway account the scratch server's sign-in link signs in
# (core/dev_sign_in.py); empty, and the link not routed, on any other server.
SEVERINO_SCRATCH_ACCOUNT = scratch_account(
    debug=DEBUG,
    profile=env_str("HQ_DEV_PROFILE"),
    host=env_str("UVICORN_HOST"),
    account=env_str("HQ_DEV_ACCOUNT"),
    testing=RUNNING_TESTS,
)
