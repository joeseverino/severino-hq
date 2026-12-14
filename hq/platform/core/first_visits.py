"""Each listed page asked once as a new process starts, so no reader's visit is its first.

A process that starts pays, on the first visit to each page, for the modules the
page loads, the templates it compiles and every answer it derives, since a new
release finds none stored (``code_identity``). The keeper asks these pages on
its own thread once it starts (``ahead.keeping``), as the operator who signed in
last, so the questions they ask are remembered and kept current like any
reader's. It signs nobody in: the session it reads them through records no
sign-in, lives a few minutes at most and is deleted when the walk ends.
"""

import logging
import time
from collections.abc import Callable
from importlib import import_module

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user_model
lazy from django.test import Client

from hq.platform.application.role_choices import Role
lazy from hq.platform.core import redirects
lazy from hq.platform.core.page_costs import listed_pages

logger = logging.getLogger("severino.ahead")

# How long the walk's session could sign a request in, in seconds, were the
# process to end before it deletes it.
LASTS = 300


def walk(between: Callable[[], bool] = lambda: True) -> int:
    """Ask each listed page once, while ``between``, run before each, says to
    go on; how many were asked."""

    operator = (
        get_user_model()
        ._default_manager.filter(person_role__role=Role.OPERATOR, is_active=True)
        .order_by("-last_login", "pk")
        .first()
    )
    if operator is None:
        return 0
    session = _session(operator)
    client = Client(HTTP_HOST=settings.SEVERINO_SITE_HOST, raise_request_exception=False)
    client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
    started = time.monotonic()
    asked = 0
    try:
        for page in listed_pages():
            if not between():
                break
            redirects.follow(lambda address: client.get(address, secure=True), page)
            asked += 1
    finally:
        session.delete()
    logger.info("ahead.first_visits pages=%d ms=%d", asked, (time.monotonic() - started) * 1000)
    return asked


def _session(user):
    """A saved session that reads as ``user``'s, made without signing them in.

    Saved, because a page reads its session from the store by its cookie,
    and with single sign-on on, one with no live ID token is sent to the
    identity provider (``oidc.HQSessionRefresh``) whoever the request names."""

    session = import_module(settings.SESSION_ENGINE).SessionStore()
    session[SESSION_KEY] = user._meta.pk.value_to_string(user)
    session[BACKEND_SESSION_KEY] = settings.AUTHENTICATION_BACKENDS[0]
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session.set_expiry(LASTS)
    # With single sign-on on, an ID token with no expiry counts as expired.
    session["oidc_id_token_expiration"] = session.get_expiry_date().timestamp()
    session.save()
    return session
