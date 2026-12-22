"""The changes to a Worker and an Access application their findings name,
each derived from what HQ read of the account, never from the caller's input
beyond which Worker or name.

- Closing a Worker's workers.dev address keeps it off workers.dev and Preview
  URLs, under Workers Scripts Write; it never deploys, so nothing of the
  Worker's code or settings moves, and only a Worker HQ reads answering there
  and at a custom domain is taken.
- Removing a name takes a hostname nothing routes off every Access
  application that names it, under Access: Apps and Policies Write; a name
  anything answers at, a wildcard's included, is refused, and an application
  left in front of nothing is refused by the controller. Its declaration is
  gone once its apply ends (``ends_with``), so a name routed again later is
  never taken off again.

Each is an ordinary declaration write, applied by the controller's reconcile,
which reads first and sends only what differs, so asking again changes
nothing. An agent's call waits for a person.
"""

from collections.abc import Mapping
from typing import Any

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_adapters.cloudflare import ACCESS_NAMES_KIND, WORKERS_DEV_KIND
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND, WorkerRecord

from .approval_subjects import Change, Declaration, Declares, every_call
from .checks import Need, Reading
from .command_target import Target
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError
from .resource_operations import OperationCommand, declare
from .security import Capability
from .workers import WORKER
lazy from .facts import inventory_records
lazy from .paths import answers_at

CLOSE_WORKERS_DEV = "infrastructure.worker.workers_dev.close"
REMOVE_ACCESS_NAME = "infrastructure.access_name.remove"


WORKER_ACCOUNT = Need(
    "worker-account",
    lambda worker: (
        Reading.met() if worker.account_id else Reading.unavailable("HQ has not read which account the Worker runs in.")
    ),
    "No account runs the Worker",
)
CUSTOM_DOMAIN = Need(
    "worker-custom-domain",
    lambda worker: bool(worker.domains),
    "The Worker answers at no custom domain, so workers.dev is the only address it has",
)


def _off_workers_dev(worker: WorkerRecord) -> Change:
    """The Worker's switches as read, both off, kept so by a declaration of its own."""

    switches = {"workers.dev address": worker.on_workers_dev, "Preview URLs": worker.previews}
    return Change(
        kind=WORKER_KIND,
        key=worker.name,
        before=switches,
        after=dict.fromkeys(switches, False),
        declares=(Declaration(spec={"account_id": worker.account_id, "worker": worker.name}),),
    )


def _names_of(record: Mapping[str, Any]) -> list[str]:
    """The names an Access application stands in front of, as its reading gives them."""

    return sorted({normalized_hostname(host) for host in OBSERVATIONS[ACCESS_APP_KIND].hostnames(record)})


def _naming(name: str) -> list[Mapping[str, Any]]:
    """The Access applications HQ reads that name ``name``."""

    return [record for _read, record in inventory_records(ACCESS_APP_KIND) if name in _names_of(record)]


def _named(sent: str | int) -> str | None:
    """The name a call sends, where an Access application HQ reads names it."""

    name = normalized_hostname(str(sent))
    return name if _naming(name) else None


ACCESS_NAME = Target(noun="Access name", find=_named, sent_as="slug", named_by="hostname")


def _without_name(name: str) -> Change:
    """The names of each application naming it, as read, and those it would be
    left with, kept off by a declaration for each."""

    if answers_at(name):
        raise PolicyError("Something answers at that name, so its Access applications keep it.")

    def kept_off(record: Mapping[str, Any]) -> Declaration:
        application = {"account_id": record.get("account_id"), "app_id": record.get("id")}
        held = ManagedResource.objects.filter(
            kind=ACCESS_NAMES_KIND, **{f"spec__{field}": value for field, value in application.items()}
        )
        waiting = held.values_list("spec__removed", flat=True).first() or ()
        # A removal still waiting keeps only the names nothing answers at now.
        removed = sorted({*(each for each in waiting if not answers_at(each)), name})
        return Declaration(spec={**application, "removed": removed})

    naming = _naming(name)
    fronts = {str(record.get("name") or record.get("id", "")): _names_of(record) for record in naming}
    return Change(
        kind=ACCESS_APP_KIND,
        key=name,
        before=fronts,
        after={app: [host for host in hosts if host != name] for app, hosts in fronts.items()},
        declares=tuple(map(kept_off, naming)),
    )


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            CLOSE_WORKERS_DEV,
            "Turn off a Worker's workers.dev address and Preview URLs, so it answers only at its custom domains.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            declare,
            WORKER,
            needs=(WORKER_ACCOUNT, CUSTOM_DOMAIN),
            change=Declares(WORKERS_DEV_KIND, _off_workers_dev),
            waits=every_call,
            execution_notes=(
                "Keep it off workers.dev and Preview URLs, sending only what differs; nothing is deployed.",
            ),
            label="Turn off a Worker's workers.dev address",
            verb="Turn off workers.dev",
            wants="turn off the workers.dev address of {target}",
        ),
        CapabilitySpec(
            REMOVE_ACCESS_NAME,
            "Take a name nothing answers at off every Cloudflare Access application that names it.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            declare,
            ACCESS_NAME,
            change=Declares(ACCESS_NAMES_KIND, _without_name),
            waits=every_call,
            execution_notes=(
                "Take it off each application's destinations, keeping every other field as Cloudflare holds it.",
                "Refuse an application it would leave in front of nothing.",
            ),
            label="Remove a name from Access applications",
            verb="Remove name",
            wants="remove {target} from its Access applications",
        ),
    )
