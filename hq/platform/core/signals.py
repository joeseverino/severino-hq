"""Wire up login/logout audit events, a new superuser's role, database upkeep after a migration, and what a changed setting invalidates."""

from django.conf import settings
from django.contrib.auth.signals import (
    user_logged_in,
    user_logged_out,
    user_login_failed,
)
from django.core.signals import setting_changed
from django.db import connections
from django.db.models.signals import post_migrate, post_save
from django.dispatch import receiver

lazy from hq.platform.application import roles, routes

from . import append_only
from .audit import record_event
from .database import optimize
from .models import AuditLog
lazy from .network import client_ip
lazy from .revisions import after_migrate


@receiver(user_logged_in)
def _on_login(user, **kwargs):
    record_event(
        action=AuditLog.Action.LOGIN,
        obj=user,
        type_label="User",
        message=f"{user} signed in",
        user=user,
    )


@receiver(user_logged_out)
def _on_logout(user, **kwargs):
    if user is None:
        return
    record_event(
        action=AuditLog.Action.LOGOUT,
        obj=user,
        type_label="User",
        message=f"{user} signed out",
        user=user,
    )


@receiver(user_login_failed)
def _on_login_failed(credentials, request=None, **kwargs):
    """Record the attempt, including where it came from.

    The source address is not decoration. `core.throttle` reads these rows back
    to decide whether sign-in is currently barred, so an attempt logged without
    one is an attempt the lockout cannot count: a password sprayed across
    many usernames would leave nothing for the per-source rule to see.
    """

    username = credentials.get("username", "") if credentials else ""
    ip = client_ip(request) if request is not None else ""
    record_event(
        action=AuditLog.Action.LOGIN_FAILED,
        type_label="User",
        message=f"Failed login attempt for {username!r}",
        metadata={"username": username, "ip": ip},
    )


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="hq.core.superuser_is_an_operator")
def _superuser_is_an_operator(instance, created, *, raw=False, **kwargs):
    """A superuser the host's shell makes (createsuperuser, a seed) operates HQ until a sign-in resolves its role."""

    if created and not raw and instance.is_superuser:
        roles.give_operator(instance)


@receiver(post_migrate, dispatch_uid="hq.core.after_migrate")
def _after_migrate(sender, using, **kwargs):
    # Sent once per app after the whole migrate, so every app's tables exist;
    # this app's is the one that answers, so once per run. Every container
    # start migrates, which is also optimize's daily floor. Nothing here may
    # grow with a table's rows: migrate runs before HQ serves, so its cost is
    # the release's, and work over rows is a job once HQ serves. The one
    # exception is a search index read from its table, built again only where
    # it does not stand as declared (``search_index.in_place``).
    if sender.name == "hq.platform.core":
        after_migrate(using)
        append_only.install(connections[using])
        optimize(using)


@receiver(setting_changed)
def _forget_routes(**_kwargs):
    routes.forget()
