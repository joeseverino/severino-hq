"""The controller's standing a test needs, written as its heartbeat.

A test's database starts with no heartbeat, so a test that needs a controller
says when it last arrived here, and one that needs none says nothing.
"""

from datetime import timedelta

from django.utils import timezone

from hq.platform.core.models import UpstreamReading

from . import cadence, readings


def controller_arrived(ago: timedelta = timedelta(0)) -> None:
    """The controller last reached this HQ ``ago``: its heartbeat, that old."""

    readings.record(readings.heartbeat(cadence._CONTROLLER), {}, observed_at=timezone.now() - ago)


def controller_never_arrived() -> None:
    """No heartbeat here, whatever the test's setup wrote: only its readings can say a controller ran."""

    UpstreamReading.objects.filter(key=readings.heartbeat(cadence._CONTROLLER)).delete()
