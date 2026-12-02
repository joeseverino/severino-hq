"""The service page's bands for the Worker answering at its name: the facts
every page says of a Worker (``workers.facts``), then its latest deployments."""

from hq.domains.control_plane.observations.cloudflare import WORKER_KIND

from . import workers
from .service_context import ServiceSection


def worker(service, project) -> ServiceSection | None:
    """What Cloudflare says of the Worker answering at the service's name."""

    del project
    found = workers.at(service)
    if found is None:
        return None
    return ServiceSection(id="worker", label=f"Worker {found.name}", facts=workers.facts(found), renders=(WORKER_KIND,))


def deployments(service, project) -> ServiceSection | None:
    """The latest deployments of the Worker answering at the service's name."""

    del project
    found = workers.at(service)
    if found is None:
        return None
    return ServiceSection(
        id="worker-deployments",
        label="Deployments",
        columns=workers.DEPLOYMENT_COLUMNS,
        records=workers.deployment_rows(found),
        renders=(WORKER_KIND,),
    )
