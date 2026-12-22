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

from django.db import transaction

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_adapters.cloudflare import ACCESS_NAMES_KIND, WORKERS_DEV_KIND
lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND, WorkerRecord

from .approval_subjects import COMPARED, ApprovalSubject, every_call
from .command_target import Target
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError
from .resource_operations import OperationAsked, OperationCommand, ResourceSaved
from .security import Capability
from .workers import WORKER
lazy from .capabilities import Consented
lazy from .facts import inventory_records
lazy from .paths import answers_at
lazy from .resource_operations import declare_applied

CLOSE_WORKERS_DEV = "infrastructure.worker.workers_dev.close"
REMOVE_ACCESS_NAME = "infrastructure.access_name.remove"


def _worker_measured(_command: OperationCommand, worker: WorkerRecord) -> ApprovalSubject:
    """What a held close is measured against: the Worker's switches as read."""

    switches = {"workers.dev address": worker.on_workers_dev, "Preview URLs": worker.previews}
    closed = {"before": switches, "after": dict.fromkeys(switches, False)}
    return ApprovalSubject(WORKER_KIND, worker.name, {COMPARED: closed})


@transaction.atomic
def close_workers_dev(
    command: OperationCommand, *, consented: Consented, current: WorkerRecord
) -> ResourceSaved | OperationAsked:
    """Keep a Worker that answers on workers.dev and at a custom domain off workers.dev."""

    if not (current.on_workers_dev or current.previews):
        raise PolicyError("The Worker answers at neither its workers.dev address nor Preview URLs.")
    if not current.domains:
        raise PolicyError("The Worker answers at no custom domain, so workers.dev is the only address it has.")
    if not current.account_id:
        raise PolicyError("HQ has not read which account the Worker runs in.")
    spec = {"account_id": current.account_id, "worker": current.name}
    return declare_applied(WORKERS_DEV_KIND, spec, command, consented=consented)


def _names_of(record: dict) -> list[str]:
    """The names an Access application stands in front of, as its reading gives them."""

    return sorted({normalized_hostname(host) for host in OBSERVATIONS[ACCESS_APP_KIND].hostnames(record)})


def _naming(name: str) -> list[dict]:
    """The Access applications HQ reads that name ``name``."""

    return [record for _read, record in inventory_records(ACCESS_APP_KIND) if name in _names_of(record)]


def _named(sent: str | int) -> str | None:
    """The name a call sends, where an Access application HQ reads names it."""

    name = normalized_hostname(str(sent))
    return name if _naming(name) else None


ACCESS_NAME = Target(noun="Access name", find=_named, sent_as="slug", named_by="hostname")


def _name_measured(_command: OperationCommand, name: str) -> ApprovalSubject:
    """What a held removal is measured against: the names of each application
    naming it, as read, and those it would be left with."""

    fronts = {str(record.get("name") or record.get("id", "")): _names_of(record) for record in _naming(name)}
    left = {app: [host for host in hosts if host != name] for app, hosts in fronts.items()}
    return ApprovalSubject(ACCESS_APP_KIND, name, {COMPARED: {"before": fronts, "after": left}})


@transaction.atomic
def remove_access_name(
    command: OperationCommand, *, consented: Consented, current: str
) -> ResourceSaved | OperationAsked:
    """Take a name nothing routes off every Access application that names it."""

    if answers_at(current):
        raise PolicyError("Something answers at that name, so its Access applications keep it.")
    answers = []
    for record in _naming(current):
        held = (
            ManagedResource.objects.filter(
                kind=ACCESS_NAMES_KIND, spec__account_id=record.get("account_id"), spec__app_id=record.get("id")
            )
            .values_list("spec__removed", flat=True)
            .first()
        )
        # A removal still waiting keeps only the names nothing answers at now.
        removed = sorted({*(each for each in held or () if not answers_at(each)), current})
        spec = {"account_id": record.get("account_id"), "app_id": record.get("id"), "removed": removed}
        answers.append(declare_applied(ACCESS_NAMES_KIND, spec, command, consented=consented))
    return answers[-1]


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            CLOSE_WORKERS_DEV,
            "Turn off a Worker's workers.dev address and Preview URLs, so it answers only at its custom domains.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            OperationCommand,
            close_workers_dev,
            WORKER,
            writes=(WORKERS_DEV_KIND,),
            waits=every_call,
            measured=_worker_measured,
            execution_notes=(
                "Refuse a Worker HQ does not read, one already off workers.dev, or one with no custom domain.",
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
            remove_access_name,
            ACCESS_NAME,
            writes=(ACCESS_NAMES_KIND,),
            waits=every_call,
            measured=_name_measured,
            execution_notes=(
                "Refuse a name any DNS record answers for, wildcards included, or one no Access application names.",
                "Take it off each application's destinations, keeping every other field as Cloudflare holds it.",
                "Refuse an application it would leave in front of nothing.",
            ),
            label="Remove a name from Access applications",
            verb="Remove name",
            wants="remove {target} from its Access applications",
        ),
    )
