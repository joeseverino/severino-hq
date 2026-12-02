"""The account's Workers as Cloudflare runs them, from the ``cloudflare.worker``
reading, and the facts every page says of one, in the same words: the Events
page of the events Worker, a service page of the Worker answering at its name."""

from collections.abc import Sequence
from datetime import datetime

from django.utils.text import get_text_list

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerDeploymentRecord, WorkerRecord
lazy from hq.domains.control_plane.observations.contract import stored_record, stored_records

from .absence import Absent, NoneHeld, Unreadable
from .card_items import Answer, Kpi
from .labels import dotted
from .moments import when
from .projection import read_once
from .tables import Cell
from .tone import Phrase, Tone
from .ui import counted, measured
lazy from .facts import Subject, readings, stored_snapshots

# A count the reading's invocations part did not read.
REFUSED = Unreadable("refused")
# What a Worker's deployments are listed under, each a row.
DEPLOYMENT_COLUMNS = ("Version", "Source", "By", "Deployed")


def workers() -> tuple[WorkerRecord, ...]:
    """Every Worker every connection read, as its stored records say it."""

    return read_once("workers.all", _workers)


def _workers() -> tuple[WorkerRecord, ...]:
    found: list[WorkerRecord] = []
    for row in stored_snapshots().get(WORKER_KIND, ()):
        found += [record for record in stored_records(WORKER_KIND, row.records) if isinstance(record, WorkerRecord)]
    return tuple(found)


def named(name: str) -> WorkerRecord | None:
    """The Worker called ``name``, or None."""

    return next((worker for worker in workers() if worker.name == name), None)


def at(service) -> WorkerRecord | None:
    """The Worker answering at one of ``service``'s names, or None."""

    subject = Subject.of(hostnames=(service.hostname, *service.aliases))
    joined = next(iter(readings().about(subject, kinds=(WORKER_KIND,))), None)
    return stored_record(WORKER_KIND, joined.record, WorkerRecord) if joined else None


def serving(worker: WorkerRecord) -> WorkerDeploymentRecord | None:
    """The deployment that serves it now, or None where none was made."""

    return worker.deployments[0] if worker.deployments else None


def facts(worker: WorkerRecord) -> tuple[Kpi, ...]:
    """What a page says of ``worker``, in the order it says it."""

    deployment = serving(worker)
    return (
        _fact(
            "Version",
            dotted(*(version.number for version in deployment.versions)) if deployment else NoneHeld("deployment"),
            *((f"Deployed {when(deployment.created_on)}",) if deployment and deployment.created_on else ()),
        ),
        _fact("Requests this month", REFUSED if worker.requests is None else f"{worker.requests:,}"),
        _fact("Errors this month", REFUSED if worker.errors is None else f"{worker.errors:,}"),
        _fact("CPU time this month", REFUSED if worker.cpu_time_us is None else _ms(worker.cpu_time_us)),
        _fact(
            "CPU time, p50",
            REFUSED if worker.requests is None else _ms(worker.cpu_time_p50_us),
            *((f"p99 {_ms(worker.cpu_time_p99_us)}",) if worker.cpu_time_p99_us is not None else ()),
        ),
        _fact("Custom domains", get_text_list(list(worker.domains), "and") or NoneHeld("custom domain")),
        _fact("workers.dev", worker.workers_dev or _off(), dotted("Preview URLs", _on(worker.previews))),
        _fact(
            "Bindings",
            counted(len(worker.bindings), "binding") if worker.bindings else NoneHeld("bindings"),
            *(f"{binding.name} ({binding.type})" for binding in worker.bindings),
        ),
        _fact("Logs", _on(worker.logs)),
        _fact("Traces", _on(worker.traces)),
    )


def _fact(label: str, value: str | Absent, *lines: str) -> Kpi:
    """One fact, the lines beneath its value its answer's reasons."""

    return Kpi(label, Answer(value, lines) if lines and isinstance(value, str) else value)


def _ms(micros: float | None) -> str:
    return measured(None if micros is None else micros / 1000, "ms", -1)


def _on(on: bool) -> Phrase:
    return Phrase("On", Tone.GOOD) if on else _off()


def _off() -> Phrase:
    return Phrase("Off")


def deployment_rows(worker: WorkerRecord) -> tuple[tuple[Cell, ...], ...]:
    """Each of its latest deployments as a row under ``DEPLOYMENT_COLUMNS``."""

    return tuple(_deployment_row(deployment) for deployment in worker.deployments)


def _deployment_row(deployment: WorkerDeploymentRecord) -> tuple[Cell, ...]:
    return (
        Cell(dotted(*(_version(each.number, each.tag) for each in deployment.versions))),
        Cell(deployment.source),
        Cell(deployment.author_email),
        Cell(moment=deployment.created_on, muted=True),
    )


def _version(number: int | None, tag: str) -> str:
    return " ".join(part for part in (str(number) if number is not None else "", tag[:12]) if part)


def deployed_at(worker: WorkerRecord | None) -> datetime | None:
    """When the deployment serving it was made."""

    deployment = serving(worker) if worker else None
    return deployment.created_on if deployment else None


def versions(worker: WorkerRecord | None) -> Sequence[tuple[int | None, str]]:
    """(number, tag) of each version the serving deployment serves."""

    deployment = serving(worker) if worker else None
    return tuple((version.number, version.tag) for version in deployment.versions) if deployment else ()
