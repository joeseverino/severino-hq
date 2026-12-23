"""The service page's bands for the Worker answering at its name: the facts
every page says of a Worker (``workers.facts``), then its latest deployments."""

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND

from . import workers
from .page_body import Section, listed


def worker(service, project) -> Section | None:
    """What Cloudflare says of the Worker answering at the service's name."""

    del project
    found = workers.at(service)
    if found is None:
        return None
    return Section(f"Worker {found.name}", workers.facts(found), id="worker", renders=(WORKER_KIND,))


def deployments(service, project) -> Section | None:
    """The latest deployments of the Worker answering at the service's name."""

    del project
    found = workers.at(service)
    if found is None:
        return None
    table = listed(workers.DEPLOYMENT_COLUMNS, workers.deployment_rows(found))
    return Section("Deployments", table, renders=(WORKER_KIND,))
