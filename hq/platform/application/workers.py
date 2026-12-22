"""The account's Workers as Cloudflare runs them, from the ``cloudflare.worker``
reading, and the facts every page says of one, in the same words: the Events
page of the events Worker, a service page of the Worker answering at its name."""

from collections.abc import Sequence
from datetime import datetime

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND, WorkerDeploymentRecord, WorkerRecord
lazy from hq.domains.control_plane.observations import stored_record

from .absence import Absent, NoneHeld, Unreadable
from .card_items import Answer, Kpi
from .command_target import Target
from .labels import Listed, dotted, say
from .moments import when
from .projection import projected
from .tables import Cell
from .tone import Phrase, Tone
from .ui import counted, measured
lazy from .facts import Subject, loaded, readings, stored_snapshots

# A count the reading's invocations part did not read.
REFUSED = Unreadable("refused")
# What a Worker's deployments are listed under, each a row.
DEPLOYMENT_COLUMNS = ("Version", "Source", "By", "Deployed")


@projected
def workers() -> tuple[WorkerRecord, ...]:
    """Every Worker every connection read, as its stored records say it."""

    return tuple(record for row in stored_snapshots().get(WORKER_KIND, ()) for record in loaded(row, WorkerRecord))


def named(name: str) -> WorkerRecord | None:
    """The Worker called ``name``, or None."""

    return next((worker for worker in workers() if worker.name == name), None)


WORKER = Target(
    noun="Worker",
    named_by="script name",
    find=named,
    sent_as="slug",
    names=lambda: (worker.name for worker in workers()),
)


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
            str(dotted(*(version.number for version in deployment.versions))) if deployment else NoneHeld("deployment"),
            say(t"Deployed {when(deployment.created_on)}") if deployment and deployment.created_on else "",
        ),
        _fact("Requests this month", REFUSED if worker.requests is None else f"{worker.requests:,}"),
        _fact("Errors this month", REFUSED if worker.errors is None else f"{worker.errors:,}"),
        _fact("CPU time this month", REFUSED if worker.cpu_time_us is None else _ms(worker.cpu_time_us)),
        _fact(
            "CPU time, p50",
            REFUSED if worker.requests is None else _ms(worker.cpu_time_p50_us),
            f"p99 {_ms(worker.cpu_time_p99_us)}" if worker.cpu_time_p99_us is not None else "",
        ),
        _counting(
            "Custom domains",
            worker.domains,
            counted(len(worker.domains), "custom domain", "custom domains"),
            NoneHeld("custom domain"),
        ),
        _fact("workers.dev", worker.workers_dev or _off(), dotted("Preview URLs", _on(worker.previews))),
        _counting(
            "Bindings",
            tuple(f"{each.name} ({each.type})" for each in worker.bindings),
            counted(len(worker.bindings), "binding"),
            NoneHeld("bindings"),
        ),
        _fact("Logs", _on(worker.logs)),
        _fact("Traces", _on(worker.traces)),
    )


def _fact(label: str, value: str | Absent, line: str | Listed[str] = "") -> Kpi:
    """One fact, the line beneath its value its answer's reason."""

    return Kpi(label, Answer(value, (line,)) if line and isinstance(value, str) else value)


def _counting(label: str, each: Sequence[str], count: str, none: Absent) -> Kpi:
    """A fact of the things it counts: none, the one alone, or their count
    opening the list of them."""

    if len(each) < 2:
        return Kpi(label, each[0] if each else none)
    return Kpi(label, Answer(count, each=tuple(each)))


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
        Cell(parts=dotted(*(Cell(_version(each.number, each.tag)) for each in deployment.versions))),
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
