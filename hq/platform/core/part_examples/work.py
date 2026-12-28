"""The examples of a run's evidence, which a row's open line lists."""

from typing import Any
lazy from datetime import UTC, datetime

from hq.platform.core.template_parts import Example
lazy from hq.domains.jobs.models import JobState
lazy from hq.platform.application import tables
lazy from hq.platform.application.run_evidence import RunEvidence
lazy from hq.platform.application.tables import Cell, DataTable, Field


def _event(
    task: str,
    outcome: str,
    *,
    host: str = "example-01",
    ran_for: str = "",
    message: str = "",
    warnings: tuple[str, ...] = (),
    data: str = "",
) -> dict[str, Any]:
    """A task's outcome as a run reports it (the bridge's ``RunEvent``)."""

    return {
        "host": host,
        "ran_for": ran_for,
        "task": task,
        "outcome": outcome,
        "message": message,
        "warnings": list(warnings),
        "data": data,
    }


_LONG_HOST = "example-machine-with-a-long-name-01.example.com"
_READ = "2026-07-04T09:00:00Z"


def _example_runs() -> tuple[tuple[str, JobState, str, RunEvidence], ...]:
    return (
        (
            "Run example.clear_cache",
            JobState.RUNNING,
            "Applying the example playbook.",
            RunEvidence(
                hosts=("example-01", "example-02"),
                correlation="example-investigation-7",
                worker="example-automation-worker",
                lease_until=datetime(2026, 3, 2, 9, 35, tzinfo=UTC),
                events=(
                    _event("Flush the example cache", "changed"),
                    _event(
                        "Say the example cache's settings",
                        "ok",
                        data='{"listen": 8080, "names": ["cache.example.com", "www.example.com"]}',
                    ),
                    _event("Check the example cache", "ok", host="example-02"),
                    _event("Drain the example service", "ok", host="example-03", ran_for="example-02"),
                    _event(
                        "Find the example cache's files",
                        "ok",
                        host="example-02",
                        message="Not all paths examined, check warnings for details",
                        warnings=(
                            (
                                "Skipped '/srv/example/cache' path due to this access issue: '/srv/example/cache' "
                                "is not a directory"
                            ),
                            (
                                "Skipped '/srv/example/spool' path due to this access issue: '/srv/example/spool' "
                                "is not a directory"
                            ),
                        ),
                    ),
                    _event(
                        "Restart every example service the cache feeds",
                        "started",
                        message="example-edge: restart (18 of 22)",
                    ),
                ),
            ),
        ),
        ("Scan playbooks", JobState.QUEUED, "Waiting for HQ to start it.", RunEvidence()),
        (
            "Check logins",
            JobState.SUCCEEDED,
            "",
            RunEvidence(hosts=("example-01", "example-02"), profile="example.package_admin"),
        ),
        (
            "Run example.upgrade_packages",
            JobState.FAILED,
            "The example upgrade failed on one machine.",
            RunEvidence(
                hosts=(_LONG_HOST,),
                correlation="example-investigation-with-a-correlation-id-longer-than-a-phone-is-wide-0123456789",
                events=(
                    _event(
                        "Upgrade every example package to the release the example repository pins",
                        "failed",
                        host=_LONG_HOST,
                        message="example-package-with-a-long-name 2.0.1 conflicts with "
                        "example-other-package-with-a-long-name 1.4.0, which the example machine also holds.",
                    ),
                ),
            ),
        ),
        (
            "Run example.report_disks",
            JobState.SUCCEEDED,
            "Reported every example disk.",
            RunEvidence(
                hosts=("example-01",),
                stated=(
                    {
                        "host": "example-01",
                        "kind": "host.filesystem",
                        "records": [
                            {"mount": "/", "free_bytes": 365226196992, "total_bytes": 494345830400, "read_at": _READ},
                            {
                                "mount": "/srv/example-data-with-a-longer-name",
                                "free_bytes": 0,
                                "total_bytes": 1024,
                                "read_at": _READ,
                            },
                        ],
                    },
                    {
                        "host": "example-01",
                        "kind": "apps.pull",
                        "records": [
                            {"project": "example-app", "result": "ok", "health": "healthy", "changed": True},
                            {"project": "example-app-left-alone", "result": "ok", "changed": False},
                            {
                                "project": "example-app-with-a-longer-name",
                                "result": "rolled_back",
                                "health": "unhealthy: restarted 3 times in its settle window",
                                "changed": True,
                            },
                        ],
                    },
                    {
                        "host": "example-01",
                        "kind": "apps.receipt",
                        "records": [{"revision": "c" * 40, "last_attempt": "c" * 40, "ok": False}],
                    },
                    {"host": "example-01", "kind": "example.reading_with_a_longer_name", "records": [{}, {}]},
                ),
                events=tuple(
                    _event(f"Example task {number}", outcome)
                    for number, outcome in enumerate(("ok", "changed", "skipped", "unreachable") * 3, start=1)
                ),
            ),
        ),
    )


# A run's evidence in its row's open line, as Runs,
# a machine's page and a procedure's page draw it: a run with every field,
# one with none, one whose names and messages run long, and one with many
# tasks that stated readings: a swept kind's, the applier's, and one HQ
# declares nothing of.
RUN_EVIDENCE = Example(
    '{% section "Example runs" %}{% data_table table %}{% endsection %}',
    context=lambda: {
        "table": DataTable(
            "Example runs",
            (Field("Playbook"), Field("State", kind="status"), Field("Result")),
            tuple(
                tables.Row((Cell(title), Cell.state(state), Cell(note)), evidence=evidence)
                for title, state, note, evidence in _example_runs()
            ),
        )
    },
)
