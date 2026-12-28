"""Readings the controller takes when the dashboard opens: each machine's
figures and the forecast at the configured point.

Each record is the shape the controller reports (``glance_shapes``), stamped
with when it was read, one record per machine or point.
"""

from datetime import timedelta

from pydantic import ConfigDict

from ..glance_shapes import Machine, Weather
from ..works_with import WorksWith
from .contract import ObservationRecord, ObservationSpec, Stamp
from .portainer import PROVIDER as PORTAINER

MACHINE_KIND = "machine.telemetry"
WEATHER_KIND = "nws.forecast"
PANEL_KINDS = (MACHINE_KIND, WEATHER_KIND)

# The keyless National Weather Service API the forecast comes from.
NWS = "nws"

# A dashboard reading costs a trip to a machine, so it is read again when the
# dashboard opens and it is older than this.
GLANCE_EVERY = timedelta(minutes=5)


class MachineReading(ObservationRecord, Machine):
    model_config = ConfigDict(extra="ignore", frozen=True)

    read_at: Stamp = None


class WeatherReading(ObservationRecord, Weather):
    model_config = ConfigDict(extra="ignore", frozen=True)

    read_at: Stamp = None


OBSERVATIONS = (
    # A reading, not resource state: stored on the resource it made every
    # refresh a status change, and every status change an audit row. It
    # is what a machine's Docker environment measures of it, read through the
    # connection that holds the environment.
    ObservationSpec(
        MACHINE_KIND,
        PORTAINER,
        "Machine figures",
        MachineReading,
        title=lambda record: record.key,
        relation="Load and memory of",
        every=GLANCE_EVERY,
        on_open="when the dashboard opens",
    ),
    ObservationSpec(
        WEATHER_KIND,
        NWS,
        "Weather forecast",
        WeatherReading,
        title=lambda record: str(record.city or record.point),
        relation="Forecast for",
        credential="none",
        every=GLANCE_EVERY,
        on_open="when the dashboard opens",
    ),
)

WORKS_WITH = {
    "nws": WorksWith(
        name="National Weather Service",
        reads={
            "forecast and alerts": ("nws.forecast",),
        },
    ),
}
