"""The account's Workers as Cloudflare runs them, from the ``cloudflare.worker``
reading, and the facts every page says of one, in the same words: the Events
page of the events Worker, a service page of the Worker answering at its name."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from django.utils.text import get_text_list

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations.cloudflare import (
    PAID_CPU_MS,
    PAID_REQUESTS,
    WORKER_KIND,
    WorkerDeploymentRecord,
    WorkerRecord,
    worker_addresses,
)
lazy from hq.domains.control_plane.observations.contract import stored_records

from .absence import Absent, NoneHeld, Unreadable
from .labels import dotted
from .moments import when
from .projection import read_once
from .tables import Cell
from .tone import Phrase, Tone
from .ui import counted, measured
lazy from .facts import stored_snapshots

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


def at(hostname: str) -> WorkerRecord | None:
    """The Worker answering at ``hostname``, or None."""

    wanted = normalized_hostname(hostname)
    return next((worker for worker in workers() if wanted in addresses(worker)), None)


def addresses(worker: WorkerRecord) -> tuple[str, ...]:
    """Every name ``worker`` answers at: its custom domains, then workers.dev."""

    return worker_addresses(worker.model_dump(mode="json"))


def serving(worker: WorkerRecord) -> WorkerDeploymentRecord | None:
    """The deployment that serves it now, or None where none was made."""

    return worker.deployments[0] if worker.deployments else None


@dataclass(frozen=True, slots=True)
class WorkerFact:
    """One fact of a Worker: its label, its value, and lines beneath."""

    label: str
    value: str | Absent
    detail: tuple[str, ...] = ()


def facts(worker: WorkerRecord) -> tuple[WorkerFact, ...]:
    """What a page says of ``worker``, in the order it says it."""

    deployment = serving(worker)
    return (
        WorkerFact(
            "Version",
            dotted(*(version.number for version in deployment.versions)) if deployment else NoneHeld("deployment"),
            (f"Deployed {when(deployment.created_on)}",) if deployment and deployment.created_on else (),
        ),
        WorkerFact(
            "Requests this month", *_against(worker.requests, PAID_REQUESTS, lambda count: f"{count:,}", "requests")
        ),
        WorkerFact("Errors this month", REFUSED if worker.errors is None else f"{worker.errors:,}"),
        WorkerFact(
            "CPU time this month",
            *_against(
                None if worker.cpu_time_us is None else worker.cpu_time_us / 1000,
                PAID_CPU_MS,
                lambda ms: measured(ms, "ms", -1),
                "ms",
            ),
        ),
        WorkerFact(
            "CPU time, p50",
            REFUSED if worker.requests is None else _ms(worker.cpu_time_p50_us),
            (f"p99 {_ms(worker.cpu_time_p99_us)}",) if worker.cpu_time_p99_us is not None else (),
        ),
        WorkerFact("Custom domains", get_text_list(list(worker.domains), "and") or NoneHeld("custom domain")),
        WorkerFact(
            "workers.dev",
            worker.workers_dev or _off(),
            (dotted("Preview URLs", _on(worker.previews)),),
        ),
        WorkerFact(
            "Bindings",
            counted(len(worker.bindings), "binding") if worker.bindings else NoneHeld("bindings"),
            tuple(f"{binding.name} ({binding.type})" for binding in worker.bindings),
        ),
        WorkerFact("Logs", _on(worker.logs)),
        WorkerFact("Traces", _on(worker.traces)),
    )


def _against(value: float | None, included: int, said, unit: str) -> tuple[str | Absent, tuple[str, ...]]:
    """A month's figure and its share of what Workers Paid includes."""

    if value is None:
        return REFUSED, ()
    share = measured(value / included * 100, "%", -2)
    return said(value), (f"{share} of {included:,} {unit} included",)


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
        Cell(when(deployment.created_on) if deployment.created_on else "", muted=True),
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
