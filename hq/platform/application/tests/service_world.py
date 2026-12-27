"""A declared world of services, and the readings that call one healthy.

Every hostname here is under ``example.com`` or ``example.test``. This repository
is public, and a fixture is documentation whether or not it was meant to be.
"""

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.platform.core.testing import declare

from ..inventory_testing import store

APP_HOST = {
    "name": "app-host",
    "role": "Docker host",
    "addresses": ["10.0.0.10"],
}


def declare_world(*, containers: bool = False):
    """The machine these tests forward to, and optionally what answers on it."""

    declare("app-host", "machine", APP_HOST)
    if not containers:
        return
    ports = {"web": 8000, "cache": 6379}
    named = {name: {"connection_ref": "a-portainer", "host": "app-host", "name": name} for name in ports}
    for name, spec in named.items():
        declare(f"app-host-{name}", "portainer.container", spec)
    store(
        "portainer.container", *({**spec, "state": "running", "ports": [ports[name]]} for name, spec in named.items())
    )


def healthy(resource: ManagedResource) -> ManagedResource:
    resource.conditions = [{"type": "Ready", "status": True, "reason": "", "message": ""}]
    resource.last_observed_at = timezone.now()
    resource.observed_generation = resource.generation
    resource.save(update_fields=["conditions", "last_observed_at", "observed_generation"])
    return resource


def facet(service, facet_id):
    """One facet of a service, by name rather than by position."""

    return next(item for item in service.facets if item.id == facet_id)
