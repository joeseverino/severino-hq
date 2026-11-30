from datetime import datetime

from django.db import migrations

# Each kept release becomes a header and a flat list of measurements, as
# ``release_measures`` declares them; the names are written out so this
# migration reads the same whatever the registry becomes.
BASES = {"anonymous memory": "container.memory.rss", "in use, less file cache": "container.memory.working_set"}
HEADER = ("went_live_at", "subject", "failed", "extensions", "pages_unread")


def _figure(found: list, testbed: str, measure: str, value, subject: str = "") -> None:
    if value is not None:
        found.append({"measure": measure, "subject": subject, "value": value, "testbed": testbed})


def _seconds(start, end) -> float | None:
    if not start or not end:
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def _taken(old: dict) -> list:
    """A release HQ read itself: its rehearsal's pages and container, and production's."""

    found: list = []
    for page in old.get("pages") or ():
        path = page["page"]
        rows = page.get("rows") or 0
        _figure(found, "rehearsal", "hq.page.queries", page["queries"] - page["repeated_queries"], path)
        _figure(found, "rehearsal", "hq.page.queries.repeated", page["repeated_queries"], path)
        _figure(found, "rehearsal", "hq.page.rows", rows, path)
        _figure(found, "rehearsal", "hq.page.html.size", page["html_bytes"] - page["row_html_bytes"], path)
        _figure(found, "rehearsal", "hq.page.html.row.size", page["row_html_bytes"] / rows if rows else None, path)
        _figure(found, "rehearsal", "http.response.status_code", page["status"], path)
    _figure(found, "rehearsal", "hq.walk.pages", len(old.get("pages") or ()) or None)
    _figure(found, "rehearsal", "container.memory.usage", old.get("rehearsal_memory"), "before the walk")
    _figure(found, "rehearsal", "hq.container.memory.peak", old.get("rehearsal_peak"))
    _figure(found, "rehearsal", "hq.ready.duration", old.get("ready_seconds"))
    memory = BASES.get(old.get("memory_basis") or "", "container.memory.usage")
    _figure(found, "production", memory, old.get("memory"))
    _figure(found, "production", "hq.container.memory.peak", old.get("memory_peak"))
    up = _seconds(old.get("started_at"), old.get("runtime_read_at"))
    if old.get("cpu_time") and up:
        _figure(found, "production", "container.cpu.usage", round(old["cpu_time"] / (up * 1e9), 4))
    for run in old.get("units") or ():
        _figure(
            found,
            "production",
            "hq.unit.run.duration",
            _seconds(run.get("started_at"), run.get("ended_at")),
            run["unit"],
        )
    return found


def _reported(report: dict) -> list:
    """A release the Mac's report measured: its showcase seed's run, and
    production as the Mac read it. A report of another commit keeps nothing."""

    found: list = []
    if report.get("kind") == "record":
        return found
    mac = report.get("mac") or {}
    queries, repeated = mac.get("queries"), mac.get("repeated_queries")
    _figure(found, "mac-showcase", "hq.walk.pages", mac.get("pages"))
    _figure(found, "mac-showcase", "hq.page.queries", queries - repeated if None not in (queries, repeated) else None)
    _figure(found, "mac-showcase", "hq.page.queries.repeated", repeated)
    _figure(found, "mac-showcase", "hq.page.rows", mac.get("rows"))
    _figure(found, "mac-showcase", "hq.page.html.size", mac.get("page_bytes"))
    _figure(found, "mac-showcase", "container.memory.rss", mac.get("memory_idle"), "when idle")
    _figure(found, "mac-showcase", "container.memory.rss", mac.get("memory_after_pass"), "after every page")
    _figure(found, "mac-showcase", "hq.ready.duration", mac.get("cold_start"))
    if report.get("kind") != "raw":
        _figure(found, "mac-showcase", "container.memory.rss", report.get("memory"), "in production")
        _figure(found, "mac-showcase", "hq.container.memory.peak", report.get("memory_peak"), "in production")
        if report.get("cpu_time") and report.get("uptime"):
            cores = round(report["cpu_time"] / (report["uptime"] * 1e9), 4)
            _figure(found, "mac-showcase", "container.cpu.usage", cores, "in production")
    return found


def measured(apps, _schema_editor):
    for snapshot in apps.get_model("core", "ReleaseSnapshot").objects.all():
        old = snapshot.readings
        if "measurements" in old:
            continue
        report = old.get("imported")
        new = {key: old[key] for key in HEADER if old.get(key)}
        if report is not None:
            new.pop("pages_unread", None)
            if report.get("kind") == "raw":
                new["deployed"] = False
        new["measurements"] = _reported(report) if report is not None else _taken(old)
        snapshot.readings = new
        snapshot.save(update_fields=["readings"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0044_release_snapshot"),
    ]

    operations = [
        migrations.RunPython(measured, migrations.RunPython.noop),
    ]
