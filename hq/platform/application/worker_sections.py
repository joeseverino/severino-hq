"""The service page's bands for the Worker answering at its name: the facts
every page says of a Worker (``workers.facts``), then its latest deployments."""

from dataclasses import replace

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND

from . import workers
from .service_context import Cell, ServiceSection
from .tone import Phrase


def _cell(fact: workers.WorkerFact) -> Cell:
    lines = tuple(Cell(line, muted=True) for line in fact.detail)
    if isinstance(fact.value, Phrase) and fact.value.tone:
        return replace(Cell.toned(fact.value, fact.value.tone), lines=lines)
    return Cell(fact.value, lines=lines)


def worker(service, project) -> ServiceSection | None:
    """What Cloudflare says of the Worker answering at the service's name."""

    del project
    found = workers.at(service.hostname)
    if found is None:
        return None
    said = workers.facts(found)
    return ServiceSection(
        id="worker",
        label=f"Worker {found.name}",
        columns=tuple(fact.label for fact in said),
        records=(tuple(_cell(fact) for fact in said),),
        renders=(WORKER_KIND,),
    )


def deployments(service, project) -> ServiceSection | None:
    """The latest deployments of the Worker answering at the service's name."""

    del project
    found = workers.at(service.hostname)
    if found is None:
        return None
    return ServiceSection(
        id="worker-deployments",
        label="Deployments",
        columns=workers.DEPLOYMENT_COLUMNS,
        records=workers.deployment_rows(found),
        renders=(WORKER_KIND,),
    )
