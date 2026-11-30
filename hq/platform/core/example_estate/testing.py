"""The example estate's stand-ins for what no database row holds: the host a
production request is answered on, and where receipt files are written."""

import tempfile
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from itertools import count
from pathlib import Path
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from hq.domains.receipts.models import Receipt
from hq.platform.application.derivation_testing import following

from . import doors
from .names import HQ, HQ_REVISION, HQ_SOURCE, LAN, SSO, container_id

__all__ = ("as_production", "clock_at", "sign_in", "throwaway_media")

PEAK = 118 * 1_048_576


@contextmanager
def as_production():
    """The settings and host facts a production request is answered under."""

    # The estate's controller reports to this HQ, so its pages ask for their
    # readings as production's do (cadence.WorkerStanding.here).
    heartbeat = Path(tempfile.mkdtemp()) / "controller-heartbeat"
    heartbeat.touch()
    # Its own cgroup, as its container shows it: the most it held since it started.
    (heartbeat.parent / "memory.peak").write_text(f"{PEAK}\n")
    with ExitStack() as stack:
        stack.enter_context(
            override_settings(
                ALLOWED_HOSTS=[HQ],
                SEVERINO_SITE_HOST=HQ,
                SEVERINO_TRUSTED_PROXIES=["172.18.0.0/16"],
                AUTHENTICATION_BACKENDS=[SSO],
                SESSION_COOKIE_SECURE=True,
                SESSION_COOKIE_NAME="__Host-sessionid",
                SECURE_SSL_REDIRECT=True,
                SECURE_SSL_HOST=HQ,
                SEVERINO_CONTROLLER_HEARTBEAT=str(heartbeat),
                SEVERINO_CGROUP_DIR=str(heartbeat.parent),
                # The commit this build says it is, and where it came from.
                SEVERINO_HQ_REVISION=HQ_REVISION,
                SEVERINO_HQ_SOURCE=HQ_SOURCE,
                # The resource its agents' tokens are for, which turns on the MCP endpoint.
                SEVERINO_API_RESOURCE=f"https://{HQ}/api",
            )
        )
        # Facts about the host HQ runs on, which no database row holds.
        stack.enter_context(mock.patch("hq.platform.application.hq_self.host_addresses", return_value=frozenset({LAN})))
        stack.enter_context(
            mock.patch("hq.platform.application.request.path.own_container_id", return_value=container_id("hq"))
        )
        stack.enter_context(throwaway_media())
        yield


@contextmanager
def throwaway_media():
    """Receipt files go to a throwaway folder, never the configured one."""

    storage = Receipt._meta.get_field("file").storage
    media = tempfile.mkdtemp()
    with mock.patch.object(storage, "base_location", media), mock.patch.object(storage, "location", media):
        yield


def sign_in(client, owner):
    """``owner`` signed in to ``client`` through the identity provider, so the
    sign-in is recorded as the callback records a person's."""

    with doors.page(doors.SIGN_IN):
        client.force_login(owner, backend=SSO)


@contextmanager
def clock_at(at, *, ticking=False):
    """Django's clock held at ``at``, so a decision the estate dates in the
    past is written as it was then: its own time and its row's words alike.

    ``ticking`` starts it there and moves it a microsecond on at each read,
    every derivation's clock with it, so a walk's acts keep their order and
    how long the walk takes never shows in what it writes or reads.
    """

    if not ticking:
        with mock.patch.object(timezone, "now", return_value=at):
            yield
        return
    moments = (at + timedelta(microseconds=step) for step in count())
    with mock.patch.object(timezone, "now", side_effect=lambda: next(moments)), following(timezone.now):
        yield
