"""System checks on a deployment's settings, run by ``manage.py check --deploy``,
and on the pages the composed routes serve.

A system check runs before every management command, so nothing here reads the
source tree: a rule about source is an architecture test, which a gate runs
once, and one about a template is refused as it loads
(``hq.platform.core.hand_drawn``).
"""

from contextlib import suppress

from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured

lazy from hq.platform.application.domains import domain_navigation, page_name
lazy from hq.platform.application.pages import listed_routes, unreached_pages
lazy from hq.platform.core import sign_in_key


@checks.register(checks.Tags.security, deploy=True)
def deployment_identity_is_set(app_configs=None, **kwargs):
    """A deployment names its own host and sign-in issuer; the defaults are for development."""
    problems = []
    if settings.SEVERINO_SITE_HOST == "localhost":
        problems.append(
            checks.Warning(
                "The site host resolves to localhost.",
                hint="Set DJANGO_CSRF_TRUSTED_ORIGINS or DJANGO_ALLOWED_HOSTS to the host "
                "this deployment is reached at, or SEVERINO_SITE_HOST to override.",
                id="hq.W111",
            )
        )
    if not settings.OIDC_ISSUER:
        problems.append(
            checks.Warning(
                "SEVERINO_OIDC_ISSUER is unset, so every sign-in is refused.",
                hint="Set it to the identity provider's issuer URL.",
                id="hq.W112",
            )
        )
    # Where the host's TPM holds the key, no file is ever made; a choice that
    # does not read is client_key_is_chosen's.
    with suppress(ImproperlyConfigured):
        if (
            settings.SEVERINO_OIDC_ENABLED
            and isinstance(sign_in_key.holder(), sign_in_key.KeyFile)
            and not settings.OIDC_RP_CLIENT_KEY_PATH.exists()
        ):
            problems.append(
                checks.Warning(
                    "HQ has no sign-in key yet, so the identity provider refuses every sign-in.",
                    hint="Run `manage.py sign_in_key` and add the public key it prints to HQ's client at the identity "
                    "provider as a federated credential (docs/Install.md#single-sign-on).",
                    id="hq.W113",
                )
            )
    return problems


@checks.register(checks.Tags.security)
def client_key_is_chosen(app_configs=None, **kwargs):
    """What holds the sign-in key reads as the host's choice, or HQ does not
    start: the migration before the web runs these checks."""

    try:
        sign_in_key.holder()
    except ImproperlyConfigured as exc:
        return [checks.Error(str(exc), id="hq.E114")]
    return []


@checks.register(checks.Tags.security, deploy=True)
def static_live_needs_debug(app_configs=None, **kwargs):
    """Serving static files from the source trees is a development mode only."""
    if settings.STATIC_LIVE and not settings.DEBUG:
        return [
            checks.Error(
                "STATIC_LIVE is on while DEBUG is off.",
                hint="Unset DJANGO_WHITENOISE_AUTOREFRESH, or turn DEBUG on for local development.",
                id="hq.E110",
            )
        ]
    return []


@checks.register(checks.Tags.urls)
def every_page_is_reached(app_configs=None, **kwargs):
    """A page nothing links to is one no reader finds, and one below no other opens with no way back."""
    return [
        checks.Error(
            f"The page {name!r} hangs from no other.",
            hint="Give it a NavigationItem in its domain's declaration, a page_trail naming the page it opens from, "
            "or, for a page of one record, its resource a web_route.",
            id="hq.E120",
        )
        for name in unreached_pages()
    ]


@checks.register(checks.Tags.urls)
def every_listed_page_is_named(app_configs=None, **kwargs):
    """HQ lists a page by what the page calls itself, so it says so before it is drawn."""
    return [
        checks.Error(
            f"The page {route!r} has no name to be listed by.", hint="Set page_title on its view.", id="hq.E121"
        )
        for route in dict.fromkeys((*listed_routes(), *(item.under for item in domain_navigation() if item.under)))
        if not page_name(route)
    ]
