"""Typed, cached dashboard observations and their explicit refresh queue."""

from dataclasses import dataclass, replace
from datetime import timedelta
from functools import cache
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

from django.db import transaction
from django.db.models import Max
from pydantic import MISSING, Field, TypeAdapter

from hq.domains.control_plane.glance_shapes import Hour, Machine, Weather
from hq.domains.control_plane.models import (
    DashboardConfiguration,
    DashboardMachine,
    ManagedResource,
    ProviderConnection,
)
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.observations.glance import (
    MACHINE_KIND,
    NWS,
    PANEL_KINDS,
    WEATHER_KIND,
    MachineReading,
    WeatherReading,
)
from hq.domains.control_plane.observations.host import FILESYSTEM_KIND, HostFilesystemRecord
from hq.platform.application.url_query import with_query
from hq.platform.core.demo_mode import stored_values
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from .absence import UNREPORTED
from .answer_fields import CallMessage
from .asks import FAILED, REFRESHING, RUNNING, Standing
from .cadence import WorkerStanding
from .command_fields import Checked, Describe, Reason, stored_in
from .connections.reachable import ConnectionAbility, ConnectionInstance, ConnectionLink, ConnectionSpec
from .containers.state import ContainerCount
from .contracts import Effect
from .freshness import freshness
from .labels import Listed, dotted, human_bytes, lower_first
from .machines import machine
from .moments import Span, hour_of
from .pieces import Partial
from .projection import projected
from .quoted import Quoted
from .records.saves import as_sent, written
from .security import Capability
from .tables import Below, Cell, Fact, Piece, Said
from .tone import Phrase, Severity, Tone
from .ui import counted, measured
lazy from . import reading_due
lazy from .answer_clock import reached
lazy from .answers.machine import MetricPart
lazy from .connections.rows import connection_rows
lazy from .entity_links import record_name
lazy from .facts import kept_by, loaded, snapshots_of, stands
lazy from .glance_refresh import refresh_ask
lazy from .machines import machine as machine_named, machine_index
lazy from .reading_due import Row

# The National Weather Service API. The connection shows it and the glance plan
# hands it to the controller, which states no address of its own.
NWS_API = "https://api.weather.gov"


def connection_specs():
    """Emit the keyless NWS boundary without spending a discovery query."""

    def instances():
        return (
            ConnectionInstance(
                id="national-weather-service",
                label="National Weather Service",
                kind=NWS,
                detail="No key needed.",
                endpoint=NWS_API,
                credential_model="none",
                ability_names=("nws.hourly_forecast", "nws.active_alerts"),
                targets=(ConnectionLink("Dashboard weather", reverse("dashboard")),),
            ),
        )

    return (
        ConnectionSpec(
            name="hq.nws",
            label="National Weather Service",
            summary="Hourly forecast and weather alerts. No key needed.",
            required_capability=Capability.READ,
            instance_provider=instances,
            abilities=(
                # No capability: no command performs these. The dashboard reads
                # the forecast as it renders, so the family's own routes are
                # where a reader goes.
                ConnectionAbility(
                    "nws.hourly_forecast",
                    "Hourly forecast",
                    "Current conditions and the hourly forecast for the point.",
                    effect=Effect.READ,
                    grant="none",
                ),
                ConnectionAbility(
                    "nws.active_alerts",
                    "Active weather alerts",
                    "Active National Weather Service alerts for the point.",
                    effect=Effect.READ,
                    grant="none",
                ),
            ),
            web_route="dashboard",
            management_route="dashboard_glance_settings",
            documentation_url="https://www.weather.gov/documentation/services-web-api",
        ),
    )


@dataclass(frozen=True, slots=True)
class DashboardPanelSpec:
    """What a glance panel is and how its readings are shown.

    ``short_labels`` names a reading in the compact head, where every reading
    is led by its name but those ``unlabeled`` names, whose words say what
    they are ("Partly cloudy"). ``alert_metric`` is the reading drawn as the
    panel's alert chip.
    """

    id: str
    label: str
    empty: str
    icon: str
    unlabeled: tuple[str, ...] = ()
    alert_metric: str = ""
    short_labels: tuple[tuple[str, str], ...] = ()
    # The reading the head leads with, then the ones in the line under it, by
    # display label. The first lead the reading holds is the one shown.
    lead: tuple[str, ...] = ()
    caption: tuple[str, ...] = ()
    # Where the whole story is: (label, url), both built by HQ.
    link: tuple[str, str] | None = None
    # The reading whose words choose the panel's icon, by display label.
    icon_from: str = ""


def dashboard_configuration() -> DashboardConfiguration:
    return DashboardConfiguration.objects.filter(pk=1).first() or DashboardConfiguration()


# The words a forecast uses, most telling first, and the mark each earns. The
# Weather Service says "Clear" at night and "Sunny" by day.
_CONDITION_ICONS = (
    (("rain", "shower", "thunder", "drizzle", "storm"), "rain"),
    (("partly",), "weather"),
    (("cloud", "overcast", "fog", "snow"), "cloud"),
    (("sunny",), "sun"),
    (("clear",), "moon"),
)


def condition_icon(words: str, fallback: str) -> str:
    """The icon a forecast's words call for, or ``fallback``."""

    words = words.casefold()
    return next(
        (icon for keys, icon in _CONDITION_ICONS if any(key in words for key in keys)),
        fallback,
    )


def _forecast_url(point: str) -> str:
    latitude, longitude = point.split(",")
    return with_query("https://forecast.weather.gov/MapClick.php", {"lat": latitude, "lon": longitude})


def panel_specs(
    configuration: DashboardConfiguration | None = None,
) -> tuple[DashboardPanelSpec, ...]:
    configuration = configuration or dashboard_configuration()
    specs = [
        DashboardPanelSpec(
            "infrastructure",
            configuration.infrastructure_label,
            "Choose “Show on dashboard” in a machine's settings.",
            icon="server",
            short_labels=(("Containers", "containers"),),
            lead=("Containers", "CPU"),
            caption=("CPU", "Memory", "Disk"),
            link=("Containers", reverse("control_plane:containers")),
        )
    ]
    if configuration.weather_point:
        specs.append(
            DashboardPanelSpec(
                "weather",
                configuration.weather_label,
                "No forecast yet.",
                icon="weather",
                unlabeled=("Temperature", "Conditions"),
                alert_metric="Alerts",
                lead=("Temperature",),
                caption=("Conditions", "Rain", "Range"),
                link=("Forecast at weather.gov", _forecast_url(configuration.weather_point)),
                icon_from="Conditions",
            )
        )
    return tuple(specs)


@projected
def dashboard_machines() -> tuple[ManagedResource, ...]:
    """The machines the dashboard shows, read once per page: the panels and
    the first steps both ask."""

    return chosen_machines()


def chosen_machines() -> tuple[ManagedResource, ...]:
    """The enabled declared machines selected for the dashboard, in operator
    order, or the one there is where nothing is to choose between."""

    placed = tuple(
        placement.machine
        for placement in DashboardMachine.objects.select_related("machine").filter(
            machine__kind="machine", machine__enabled=True
        )
    )
    return placed or (() if several_machines() else _first_machines())


def several_machines() -> bool:
    """Whether which machine the dashboard shows is a choice: with one, it is that one."""

    return len(_first_machines()) > 1


@projected
def _first_machines() -> tuple[ManagedResource, ...]:
    """Enough of the enabled declared machines to tell one from several."""

    return tuple(ManagedResource.objects.filter(kind="machine", enabled=True)[:2])


def machine_routes(
    resources: tuple[ManagedResource, ...],
) -> dict[UUID, tuple[str, ...]]:
    provider = OBSERVATIONS[MACHINE_KIND].provider
    readers = {row.connection_ref for row in connection_rows() if row.provider == provider}
    controller_ids = set(ProviderConnection.objects.filter(reachable=True).values_list("controller_id", flat=True))
    routes = {}
    for resource in resources:
        found = machine(str(resource.spec.get("name") or resource.key))
        # Opening the machine is not enough: the connection's provider reads the kind.
        read_by = tuple(ref for ref in found.opened_by if ref in readers) if found else ()
        if read_by or resource.key in controller_ids:
            routes[resource.pk] = read_by
    return routes


def dashboard_machine_selected(resource: ManagedResource) -> bool:
    return resource in chosen_machines()


DASHBOARD_MACHINE = "dashboard.machine.select"


@dataclass(frozen=True, slots=True)
class DashboardMachineCommand:
    """Whether the machine's telemetry is shown on the dashboard."""

    selected: Annotated[
        bool, Field(title="Show on dashboard"), Describe(api="Whether the dashboard shows this machine's telemetry.")
    ]


class DashboardMachineSet(TypedDict):
    """A machine's place on the dashboard, as the call left it."""

    ok: Literal[True]
    machine: Annotated[str, Describe("The machine's key while the dashboard shows it; empty when it does not.")]


@transaction.atomic
def select_dashboard_machine(command: DashboardMachineCommand, *, current: ManagedResource) -> DashboardMachineSet:
    resource = current
    shown = DashboardMachine.objects.filter(machine=resource).exists()
    if command.selected and not shown:
        last = DashboardMachine.objects.aggregate(value=Max("position"))["value"]
        placement = DashboardMachine(machine=resource, position=(last + 1) if last is not None else 0)
        say_on_save(placement, f"{record_name(resource.kind, resource.spec, resource.key)} shown on the dashboard")
        placement.save()
    elif shown and not command.selected:
        placement = DashboardMachine.objects.select_related("machine").get(machine=resource)
        say_on_delete(placement, f"{record_name(resource.kind, resource.spec, resource.key)} taken off the dashboard")
        placement.delete()
    return {"ok": True, "machine": resource.key if dashboard_machine_selected(resource) else ""}


@cache
def _coordinates() -> TypeAdapter[tuple[float, float]]:
    return TypeAdapter(tuple[Annotated[float, Field(ge=-90, le=90)], Annotated[float, Field(ge=-180, le=180)]])


_LATITUDE = r"[+-]?(?:90(?:\.0+)?|[1-8]?[0-9](?:\.[0-9]+)?)"
_LONGITUDE = r"[+-]?(?:180(?:\.0+)?|(?:1[0-7][0-9]|[1-9]?[0-9])(?:\.[0-9]+)?)"
# A point as text: latitude,longitude in decimal degrees, each within its
# range, or nothing.
POINT = rf"^\s*(?:{_LATITUDE}\s*,\s*{_LONGITUDE}\s*)?$"


def _as_point(value: str) -> str:
    """A point sent as text, as latitude,longitude each to four places, or
    empty for none; anything else is refused as its type is validated."""

    if not value.strip():
        return ""
    latitude, longitude = _coordinates().validate_python([part.strip() for part in value.split(",")])
    return f"{latitude:.4f},{longitude:.4f}"


def _a_point(value: str) -> str:
    """``value`` as it was sent, once it reads as a point: the column's rules
    hold what was sent, and the save stores it as ``_as_point`` writes it."""

    _as_point(value)
    return value


DASHBOARD_SETTINGS = "dashboard.settings.update"


@stored_in(DashboardConfiguration)
@dataclass(frozen=True, slots=True)
class DashboardSettingsCommand:
    """Where the weather is read for, and what the glance strip calls its panels."""

    weather_point: Annotated[
        str,
        # The schema says the form; the parser refuses outside it, naming the
        # coordinate that is wrong, which a pattern's refusal cannot.
        Field(title="Weather location", json_schema_extra={"pattern": POINT}),
        Checked(_a_point, Reason("point", "must be a latitude and longitude, in decimal degrees")),
        Describe("Latitude, longitude. Blank hides it.", api="Where the weather is read for."),
    ] = ""
    weather_label: Annotated[
        str, Field(title="Name for the weather card"), Describe(api="The name the weather card shows.")
    ] = ""
    infrastructure_label: Annotated[
        str, Field(title="Name for the machine card"), Describe(api="The name the machine card shows.")
    ] = ""


class DashboardSettingsSaved(TypedDict):
    """The dashboard's settings, saved."""

    ok: Literal[True]
    message: CallMessage


def stored_settings() -> dict[str, Any]:
    stored = DashboardConfiguration.objects.filter(pk=1).first()
    return {} if stored is None else as_sent(stored, DashboardSettingsCommand)


# How each setting is stored from what was sent: a point as ``_as_point``
# writes it, an unnamed panel by its default.
_STORED_AS = {
    "weather_point": _as_point,
    "weather_label": lambda value: value.strip() or "Weather",
    "infrastructure_label": lambda value: value.strip() or "Homelab",
}


@transaction.atomic
def save_dashboard_settings(
    command: DashboardSettingsCommand, *, sent: frozenset[str] | None = None
) -> DashboardSettingsSaved:
    configuration = DashboardConfiguration.objects.select_for_update().filter(pk=1).first() or DashboardConfiguration()
    for name, value in written(command, sent).items():
        setattr(configuration, name, _STORED_AS[name](value))
    configuration.full_clean()
    say_on_save(configuration, "Dashboard settings saved")
    configuration.save()
    return {"ok": True, "message": "Dashboard settings saved."}


def _panel(
    spec: DashboardPanelSpec,
    kind: str,
    *,
    payload: dict[str, Any],
    observed_at: Any,
    subject: str,
    named: str,
    row: Row | None,
    refreshable: bool,
    head: str = "",
) -> dict[str, Any]:
    """One panel as the glance template reads it, from its spec and its reading
    as words (``machine_words``, ``weather_words``). It is the reading of
    ``subject``, which a person calls ``named`` and its ``head`` says where
    panels alike stand side by side.

    ``row`` says when it is next read and who asked, None where it never was.
    Only one a person waits on is said to be refreshing: a refresh HQ asked
    for itself keeps the last reading, or the empty state, until it lands. Due
    asks for a refresh when the dashboard opens; only an ask unanswered or
    failed says the reading is out of date."""

    shown = tuple(_glance_reading(metric, spec) for metric in payload.get("metrics", []))
    # A request nothing can answer is not a refresh in progress.
    asked_at = row.asked_at if row and refreshable else None
    awaited = bool(row and asked_at and row.awaited)
    found = freshness(kind, observed_at, asked_at=asked_at, failed=bool(payload.get("refresh_failed")))
    return {
        "id": spec.id,
        "label": spec.label,
        "reading": (kind, subject),
        "named": named,
        "subject": head,
        "empty": spec.empty,
        "icon": condition_icon(next((str(r["value"]) for r in shown if r["label"] == spec.icon_from), ""), spec.icon)
        if spec.icon_from
        else spec.icon,
        "link": {"label": spec.link[0], "url": spec.link[1]} if spec.link else None,
        "payload": payload,
        "observed_at": observed_at,
        "pending": asked_at is not None,
        "refreshing": awaited,
        "refreshable": refreshable,
        "standing": _standing(payload, refreshing=awaited),
        "due": row is None or (row.due_at is not None and reached(row.due_at)),
        "outdated": found.stale,
        "unanswered": found.unanswered,
        "freshness": found,
        "readings": shown,
        "hours": payload.get("hours", ()),
        **_head(shown, spec),
    }


def _metric(label: str, value: str, detail: str = "") -> MetricPart:
    return {"label": label, "value": value, "detail": detail}


def _used(label: str, used: int, whole: int) -> MetricPart:
    share = measured(used * 100 / whole if whole else 0, "%", 0)
    return _metric(label, share, f"{human_bytes(used)} of {human_bytes(whole)}")


@projected
def _root_filesystems() -> dict[str, HostFilesystemRecord]:
    """The root filesystem of each machine a controller runs on, by the machine's name."""

    return {
        found.name: record
        for snapshot in snapshots_of(FILESYSTEM_KIND)
        if stands(snapshot) and (found := machine_index().of(snapshot.controller_id))
        for record in loaded(snapshot, HostFilesystemRecord)
        if record.mount == "/"
    }


def _failed(failure: str) -> dict[str, Any]:
    """A panel whose last reading failed and had nothing before it to keep."""

    return {
        "summary": f"Refresh failed ({failure}).",
        "metrics": [],
        "refresh_failed": failure,
    }


def machine_words(machine: Machine, name: str, containers: ContainerCount | None = None) -> dict[str, Any]:
    """A machine's reading as its panel and its page say it: a summary
    and its metrics, each a label, a value and a detail, led by ``containers``
    where the panel says them and ended by the disk of the machine of this
    ``name``, where HQ reads it."""

    failed = {"refresh_failed": machine.refresh_failed} if machine.refresh_failed else {}
    # A machine whose containers are known only as last read has no count to lead with.
    counted_here = (
        [_metric("Containers", measured(containers.running, ""), "running")]
        if containers is not None and not containers.unread
        else []
    )
    root = _root_filesystems().get(name)
    disk = [_used("Disk", root.total_bytes - root.free_bytes, root.total_bytes)] if root else []
    if (docker := machine.docker) is not MISSING:
        return {
            "summary": str(dotted(counted(docker.cores, "core"), f"{human_bytes(docker.memory_total)} memory")),
            "metrics": [
                *counted_here,
                _metric("CPU", measured(docker.cpu_percent, "%", 0), f"of {counted(docker.cores, 'core')}"),
                _used("Memory", docker.memory_used, docker.memory_total),
                *disk,
            ],
            **failed,
        }
    if failed:
        return _failed(machine.refresh_failed)
    return {
        "summary": "No connection reads its load.",
        "metrics": disk,
    }


# A chance of rain, in percent, that the weather panel names as coming.
RAIN_CHANCE = 30


def _degrees(hour: Hour) -> str:
    return measured(None if hour.temperature is MISSING else hour.temperature, "°", -1)


def _alert_tone(weather: Weather) -> Tone:
    """The most severe tone among the alerts in force."""

    return Tone.worst((Severity.of(alert.severity).tone for alert in weather.alerts), default=Tone.NEUTRAL)


def weather_words(weather: Weather) -> dict[str, Any]:
    """The forecast as the weather panel says it: the place, its
    metrics, and the hours ahead as tiles."""

    hours = weather.hours
    if not hours and weather.refresh_failed:
        return _failed(weather.refresh_failed)
    metrics = []
    if hours:
        now = hours[0]
        metrics.append(_metric("Conditions", Quoted(now.forecast) if now.forecast else UNREPORTED.words, now.name))
        if now.temperature is not MISSING:
            metrics.append(_metric("Temperature", _degrees(now) + (now.temperature_unit or "F")))
    if temperatures := [hour.temperature for hour in hours if hour.temperature is not MISSING]:
        metrics.append(
            _metric(
                "Range",
                f"{measured(min(temperatures), '', -1)}–{measured(max(temperatures), '°', -1)}",
                f"next {Span(timedelta(hours=len(hours)))}",
            )
        )
    if rain := next(((index, hour) for index, hour in enumerate(hours) if hour.chance >= RAIN_CHANCE), None):
        index, hour = rain
        metrics.append(
            _metric(
                "Rain",
                str(dotted("Now" if index == 0 else hour_of(hour.start), measured(hour.chance, "%"))),
                hour.forecast,
            )
        )
    if hours and (wind := f"{hours[0].wind_direction} {hours[0].wind_speed}".strip()):
        metrics.append(_metric("Wind", wind, "NWS hourly forecast"))
    if alerts := weather.alerts:
        more = f" +{len(alerts) - 1}" if len(alerts) > 1 else ""
        said = Phrase((alerts[0].event or "Weather alert") + more, _alert_tone(weather))
        metrics.append(_metric("Alerts", said, alerts[0].headline))
    words = {
        "summary": ", ".join(part for part in (weather.city, weather.state) if part) or "National Weather Service",
        "metrics": metrics,
        # Each hour's time and temperature, and a chance of rain said only when
        # there is one.
        "hours": tuple(
            Fact(
                hour_of(hour.start),
                _degrees(hour),
                measured(hour.chance, "%") if hour.chance else "",
                tip=hour.forecast,
            )
            for hour in hours
        ),
    }
    if weather.refresh_failed:
        words["refresh_failed"] = weather.refresh_failed
    return words


def _head(shown: tuple[dict[str, Any], ...], spec: DashboardPanelSpec) -> dict[str, Any]:
    """The reading a panel leads with, the line under it, and its alert."""

    readings_shown = tuple(reading for reading in shown if not reading["alert"])
    by_label = {reading["label"]: reading for reading in readings_shown}
    lead = next(
        (by_label[label] for label in spec.lead if label in by_label),
        readings_shown[0] if readings_shown else None,
    )
    alert = next((reading for reading in shown if reading["alert"]), None)
    return {
        "lead": lead,
        "caption": tuple(
            by_label[label] for label in spec.caption if label in by_label and by_label[label] is not lead
        ),
        "alert": alert["value"] if alert else "",
    }


def dashboard_panels(
    configuration: DashboardConfiguration | None = None,
) -> tuple[dict[str, Any], ...]:
    configuration = configuration or dashboard_configuration()
    specs = {spec.id: spec for spec in panel_specs(configuration)}
    machine_resources = dashboard_machines()
    routes = machine_routes(machine_resources) if machine_resources else {}
    with stored_values():
        point = configuration.weather_point
    telemetry = kept_by(MachineReading, "key")
    weather = kept_by(WeatherReading, "point").get(point) if point else None
    rows = reading_due.held(PANEL_KINDS)
    panels = []
    for resource in machine_resources:
        panel_id = f"machine-{resource.pk}"
        reading = telemetry.get(resource.key)
        # Several machines' readings read alike, so each head names its own.
        named = str(resource.spec.get("name") or resource.key)
        name = named if len(machine_resources) > 1 else ""
        spec = replace(
            specs["infrastructure"],
            id=panel_id,
            label=name or specs["infrastructure"].label,
            empty="Not read yet." if resource.pk in routes else "No way to read this machine yet.",
        )
        found = machine_named(named)
        count = found.container_count if found and found.containers else None
        panels.append(
            _panel(
                spec if count is not None else replace(spec, link=None),
                MACHINE_KIND,
                payload=machine_words(
                    reading,
                    found.name if found else named,
                    count,
                )
                if reading
                else {},
                observed_at=reading.read_at if reading else None,
                subject=resource.key,
                named=named,
                row=rows.get((MACHINE_KIND, resource.key)),
                refreshable=resource.pk in routes,
                head=name,
            )
        )
    # Nothing empty takes space: with no machine chosen there is no machine
    # reading to draw, and Get started's step is what asks for one.
    if "weather" in specs:
        forecast = weather
        panels.append(
            _panel(
                specs["weather"],
                WEATHER_KIND,
                payload=weather_words(forecast) if forecast else {},
                observed_at=weather.read_at if weather else None,
                subject=point,
                named=configuration.weather_label or "Weather",
                row=rows.get((WEATHER_KIND, point)),
                # Weather rides with a machine's refresh, so it can be asked
                # for only when a controller reaches one of them.
                refreshable=bool(routes),
            )
        )
    # Current readings lead; an outdated one steps aside.
    return tuple(sorted(panels, key=lambda panel: panel["outdated"]))


def _standing(payload: dict[str, Any], *, refreshing: bool) -> Standing:
    """How the panel's last ask for a reading stands, as every ask says it:
    under way while one is pending, failed while its last reading failed."""

    if refreshing:
        return Standing(RUNNING, REFRESHING)
    if failed := payload.get("refresh_failed"):
        return Standing(FAILED, f"Last refresh failed ({failed}).")
    return Standing()


def _said_under(panel: dict[str, Any]) -> tuple[Said, ...]:
    """What needs a look under a panel's lead, then its other readings: a
    current reading's age is in its panel."""

    payload, found = panel["payload"], panel["freshness"]
    failed = payload.get("refresh_failed")
    if panel["refreshing"]:
        stands: Said = REFRESHING
    elif failed:
        stands = Phrase(panel["standing"].label, panel["standing"].tone)
    else:
        stands = Cell.reading(reading=found) if panel["outdated"] else None
    if panel["lead"]:
        # Under an alert only what it leads with stands: the panel its press opens has the rest.
        caption = (
            f"{each['unit']} {lower_first(each['value'])}" if each["unit"] else each["value"]
            for each in panel["caption"][: 1 if panel["alert"] else None]
        )
        return panel["alert"], dotted(*caption), stands
    return "" if panel["refreshing"] or failed or found.absent else payload.get("summary", ""), stands


def panel_fact(panel: dict[str, Any]) -> Fact:
    """A panel in the glance: the reading it leads with, whose press opens all of them."""

    lead = panel["lead"]
    figures = tuple(Fact(each["label"], each["value"], each["detail"]) for each in panel["readings"])
    opens = Piece(Partial.GLANCE_PANEL, {"panel": {**panel, "figures": figures}}, words=panel["label"])
    return Fact(
        panel["subject"] or panel["label"],
        Cell(
            lead["value"] if lead else panel["freshness"].absent or UNREPORTED,
            parts=Listed(Cell(lead["unit"], muted=True) if lead and lead["unit"] else None, join="spaced"),
            below=(Below("", (Cell(piece=opens),)),),
        ),
        _said_under(panel),
        icon=panel["icon"],
        tip=lead["tip"] if lead else "",
        id=f"glance-{panel['id']}",
        data={"fragment-part": panel["id"]},
    )


def controller_fact(standing: WorkerStanding) -> Fact:
    """Whether the controller still arrives: one gone quiet leaves every reading as it was."""

    return Fact(
        "Controller",
        Cell.state(standing.state, reverse("control_plane:controller"), dot=True, ink="context"),
        Cell.reading(reading=standing.heartbeat) if standing.known else None,
        icon="activity",
    )


def glance_context(
    configuration: DashboardConfiguration | None = None,
    panels: tuple[dict[str, Any], ...] | None = None,
    leading: tuple[Fact, ...] = (),
) -> dict[str, Any]:
    """What the glance template reads, for the dashboard and its own endpoint:
    ``leading``, then a fact for each panel."""

    configuration = configuration or dashboard_configuration()
    panels = dashboard_panels(configuration) if panels is None else panels
    if any(panel["refreshable"] for panel in panels):
        panels = tuple({**panel, "ask": refresh_ask(panel["standing"], panel["id"])} for panel in panels)
    return {
        "glance": (*leading, *map(panel_fact, panels)),
        # The strip is asked again for as long as a reading is on its way,
        # until its ask goes unanswered, and asks for the due ones itself when
        # the page opens.
        "dashboard_refreshing": any(panel["pending"] and not panel["unanswered"] for panel in panels),
        "dashboard_due": any(panel.get("due") for panel in panels),
    }


def _glance_reading(metric: dict[str, str], spec: DashboardPanelSpec) -> dict[str, Any]:
    """Display labels without altering the stored observation."""

    label = metric.get("label", "")
    short_label = dict(spec.short_labels).get(label, label)
    return {
        **metric,
        "label": label,
        "short_label": short_label,
        # What pointing at the reading says: its name, and its detail when it has one.
        "tip": str(dotted(label, metric.get("detail"))),
        # The name drawn before its value, but where its words already say what it is.
        "unit": "" if label in spec.unlabeled else short_label,
        "alert": bool(spec.alert_metric) and label == spec.alert_metric,
    }
