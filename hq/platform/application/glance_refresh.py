"""The dashboard glance's refresh queue: who asks for a reading, the plan the
glance pass reads, and the report it answers with."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from django.db import transaction
from django.utils import timezone
from pydantic import MISSING

from hq.domains.control_plane.glance_shapes import GlanceObservation, Machine, Weather
from hq.domains.control_plane.models import (
    DashboardConfiguration,
    ManagedResource,
    ProviderConnection,
)
from hq.domains.control_plane.observations.glance import (
    MACHINE_KIND,
    PANEL_KINDS,
    WEATHER_KIND,
    MachineReading,
    WeatherReading,
)
from hq.domains.control_plane.providers import KIND_OF_RECORD
lazy from hq.domains.control_plane.bridge_actions import Admitted, admission
lazy from hq.platform.application.routes import reverse

from . import reading_due
from .asks import QUEUED, REFRESHING, Ask, Asked, AskedAnswer, Standing
from .cadence import ask
from .command_fields import Describe
from .freshness import cadence
from .glance import (
    NWS_API,
    chosen_machines,
    dashboard_configuration,
    dashboard_panels,
    machine_routes,
    panel_specs,
)
from .moments import moment
from .reading_due import Clock
lazy from .capabilities import capability_words, command_spec
lazy from .facts import kept_by
lazy from .inventory import keep
lazy from .projection import iso

DASHBOARD_REFRESH = "dashboard.panels.refresh"
DASHBOARD_REFRESH_STALE = "dashboard.panels.refresh_due"


# The strip, which a finished ask fetches again (_dashboard_glance.html).
GLANCE_REGION = "[data-glance]"


def refresh_ask(standing: Standing, panel: str) -> Ask:
    """A panel's Refresh: an ask for every panel, standing as this one's reading does."""

    return Ask(
        capability_words(DASHBOARD_REFRESH),
        reverse("dashboard_glance"),
        standing=standing,
        follows="dashboard",
        refresh=GLANCE_REGION,
        outcome=True,
        of=panel,
    )


@dataclass(frozen=True, slots=True)
class DashboardRefreshCommand:
    """A refresh names nothing: which panels it asks for is HQ's to work out."""


class PanelsRefreshRequested(AskedAnswer):
    """The dashboard panels asked to be read again."""

    requested: Annotated[list[str], Describe("The panels asked to be read again, by id.")]


def _ask_for(panels: list[dict[str, Any]], *, message: str = "", pressed: bool = False) -> PanelsRefreshRequested:
    """Ask for a reading of each of ``panels``, recorded once; ``pressed``
    when a person asked and waits on it."""

    if panels:
        ask(panels={panel["reading"]: panel["named"] for panel in panels}, doorbell="glance", activity=pressed)
    standing = Standing(QUEUED, REFRESHING) if panels else Standing()
    return {**Asked(standing, message=message).answer(), "requested": [str(panel["id"]) for panel in panels]}


@transaction.atomic
def request_dashboard_refresh(_command: DashboardRefreshCommand) -> PanelsRefreshRequested:
    """Ask for a fresh reading of every panel a controller can read."""

    readable = [panel for panel in dashboard_panels() if panel["refreshable"]]
    return _ask_for(readable, message=command_spec(DASHBOARD_REFRESH).requested(), pressed=True)


@transaction.atomic
def request_stale_panel_refresh(_command: DashboardRefreshCommand) -> PanelsRefreshRequested:
    """Ask for the panels whose reading is due again.

    The dashboard posts this when it opens on a due reading. Only panels that
    are due, refreshable and not already waiting on a refresh are asked for,
    so repeat views of one card ask once; one whose ask went unanswered is
    asked again, so a refresh that never reached a reader is not the last.
    """

    wanted = [
        panel
        for panel in dashboard_panels()
        if panel["due"] and panel["refreshable"] and (not panel["pending"] or panel["unanswered"])
    ]
    # Posted as the page opens, which says nothing of it.
    return _ask_for(wanted)


def _asked() -> set[tuple[str, str]]:
    """Each panel's reading somebody asked for, by its kind and what of it."""

    return {reading for reading, row in reading_due.held(PANEL_KINDS).items() if row.asked_at}


def dashboard_refresh_plan(controller_id: str) -> dict[str, Any]:
    asked = _asked()
    configuration = dashboard_configuration()
    targets = chosen_machines()
    routes = machine_routes(targets) if targets else {}
    connection_refs = {ref for values in routes.values() for ref in values}
    owned = set(
        ProviderConnection.objects.filter(
            controller_id=controller_id,
            connection_ref__in=connection_refs,
            reachable=True,
        ).values_list("connection_ref", flat=True)
    )
    machines = []
    controller_owns_machine = False
    for target in targets:
        owned_connections = [ref for ref in routes.get(target.pk, ()) if ref in owned]
        if owned_connections or target.key == controller_id:
            controller_owns_machine = True
            if (MACHINE_KIND, target.key) in asked:
                machines.append(
                    {
                        "key": target.key,
                        "connections": owned_connections,
                        "request_id": f"machine-{target.pk}",
                    }
                )
    panels = []
    if machines:
        panels.append("infrastructure")
    if (WEATHER_KIND, configuration.weather_point) in asked and controller_owns_machine:
        panels.append("weather")
    return {
        "ok": True,
        "panels": panels,
        "targets": {
            "infrastructure": machines,
            "weather": {"point": configuration.weather_point, "endpoint": NWS_API},
        },
        # Every request made by now is one a reading begun after this answers.
        "as_of": iso(timezone.now()),
    }


def _answer(kind: str, subject: str, *, as_of: datetime, failed: str) -> None:
    """The reading of ``subject`` its plan asked for ``as_of`` then is stored,
    or ``failed``, so it is due its interval after, or sooner to try again."""

    clock, row = Clock(cadence(kind).every), reading_due.of(kind, (subject,))
    if failed:
        reading_due.failed(row, as_of, clock)
    else:
        reading_due.settle(row, as_of, as_of + clock.every)


def _record_machine_readings(
    observation: GlanceObservation, *, controller_id: str, as_of: Any, observed_at: Any
) -> None:
    expected = {target["key"] for target in dashboard_refresh_plan(controller_id)["targets"]["infrastructure"]}
    matched = False
    for machine in observation.machines:
        if machine.key not in expected:
            continue
        resource = ManagedResource.objects.filter(kind="machine", key=machine.key, enabled=True).first()
        if resource is None:
            continue
        matched = True
        _keep(
            MachineReading,
            "key",
            machine,
            worked=lambda kept: kept.host is not MISSING or kept.docker is not MISSING,
            now=observed_at,
        )
        _answer(MACHINE_KIND, resource.key, as_of=as_of, failed=machine.refresh_failed)
    if not matched:
        raise ValueError("No machine HQ knows matched the controller's report.")


def _record_weather_reading(
    observation: GlanceObservation, *, configuration: DashboardConfiguration, as_of: Any, observed_at: Any
) -> None:
    weather = observation.weather
    if weather is MISSING or weather.point != configuration.weather_point:
        raise ValueError("Weather was reported without a configured point.")
    _keep(WeatherReading, "point", weather, worked=lambda kept: bool(kept.hours), now=observed_at)
    _answer(WEATHER_KIND, weather.point, as_of=as_of, failed=weather.refresh_failed)


@transaction.atomic
def record_dashboard_observations(payload: list[GlanceObservation], *, admitted: Admitted) -> dict[str, Any]:
    controller_id = admission(admitted).controller_id
    configuration = dashboard_configuration()
    allowed = {spec.id for spec in panel_specs(configuration)}
    now, pending = timezone.now(), {kind for kind, _subject in _asked()}
    stored = []
    for observation in payload:
        panel_id = observation.panel_id
        if panel_id not in allowed:
            raise ValueError(f"Unknown dashboard panel {panel_id!r}.")
        if (MACHINE_KIND if panel_id == "infrastructure" else WEATHER_KIND) not in pending:
            raise ValueError(f"No refresh is pending for {panel_id!r}.")
        planned = moment(observation.as_of, naive="refuse")
        if planned is None:
            raise ValueError(f"The reading of {panel_id!r} does not say when its plan was made.")
        as_of = min(planned, now)
        if panel_id == "infrastructure":
            _record_machine_readings(observation, controller_id=controller_id, as_of=as_of, observed_at=now)
        else:
            _record_weather_reading(observation, configuration=configuration, as_of=as_of, observed_at=now)
        stored.append(panel_id)
    return {"ok": True, "recorded": stored, "observed_at": iso(now)}


def _keep[R: (MachineReading, WeatherReading)](
    record: type[R], key: str, reading: Machine | Weather, *, worked: Callable[[R], bool], now: Any
) -> None:
    """Store a panel's reading, as the controller reported it.

    A failed refresh never replaces a reading that worked. The last good reading
    keeps its own time, so the panel ages toward "Out of date" on its own, and
    the failure is carried as a note. Only a panel with nothing to show stores
    the failure itself.
    """

    failed = reading.refresh_failed
    kind = KIND_OF_RECORD[record]
    previous = kept_by(record, key).get(getattr(reading, key))
    if failed and previous is not None and worked(previous):
        carried = {**previous.stored(), "refresh_failed": failed}
        keep(kind, key, carried, read_at=previous.read or now, failed=failed)
        return
    keep(kind, key, reading.model_dump(mode="json", exclude_defaults=True), read_at=now, failed=failed)
