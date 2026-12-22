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
lazy from hq.domains.control_plane.observations.cloudflare import ACCESS_APP_KIND, WORKER_KIND

from .approval_subjects import COMPARED, ApprovalSubject, every_call, measured_by, waits_for_a_person
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound
from .resource_operations import OperationAsked, OperationCommand, ResourceSaved
from .security import Capability
lazy from . import workers
lazy from .capabilities import Consented
lazy from .facts import inventory_records
lazy from .paths import answers_at
lazy from .resource_operations import declare_applied

CLOSE_WORKERS_DEV = "infrastructure.worker.workers_dev.close"
REMOVE_ACCESS_NAME = "infrastructure.access_name.remove"


def _worker(name: str):
    return next((each for each in workers.workers() if each.name == name), None)


def _worker_measured(_command: OperationCommand, target: object = None) -> ApprovalSubject | None:
    """What a held close is measured against: the Worker's switches as read."""

    worker = _worker(str(target))
    if worker is None:
        return None
    switches = {"workers.dev address": worker.on_workers_dev, "Preview URLs": worker.previews}
    closed = {"before": switches, "after": dict.fromkeys(switches, False)}
    return ApprovalSubject(WORKER_KIND, worker.name, {COMPARED: closed})


@waits_for_a_person(every_call)
@measured_by(_worker_measured)
@transaction.atomic
def close_workers_dev(
    command: OperationCommand, *, consented: Consented, current_slug: str
) -> ResourceSaved | OperationAsked:
    """Keep a Worker that answers on workers.dev and at a custom domain off workers.dev."""

    worker = _worker(current_slug)
    if worker is None:
        raise RecordNotFound("HQ reads no Worker by that name.")
    if not (worker.on_workers_dev or worker.previews):
        raise PolicyError("The Worker answers at neither its workers.dev address nor Preview URLs.")
    if not worker.domains:
        raise PolicyError("The Worker answers at no custom domain, so workers.dev is the only address it has.")
    if not worker.account_id:
        raise PolicyError("HQ has not read which account the Worker runs in.")
    spec = {"account_id": worker.account_id, "worker": worker.name}
    return declare_applied(WORKERS_DEV_KIND, spec, command, consented=consented)


def _names_of(record: dict) -> list[str]:
    """The names an Access application stands in front of, as its reading gives them."""

    return sorted({normalized_hostname(host) for host in OBSERVATIONS[ACCESS_APP_KIND].hostnames(record)})


def _naming(name: str) -> list[dict]:
    """The Access applications HQ reads that name ``name``."""

    return [record for _read, record in inventory_records(ACCESS_APP_KIND) if name in _names_of(record)]


def _name_measured(_command: OperationCommand, target: object = None) -> ApprovalSubject | None:
    """What a held removal is measured against: the names of each application
    naming it, as read, and those it would be left with."""

    name = normalized_hostname(str(target))
    naming = _naming(name)
    if not naming:
        return None
    fronts = {str(record.get("name") or record.get("id", "")): _names_of(record) for record in naming}
    left = {app: [host for host in hosts if host != name] for app, hosts in fronts.items()}
    return ApprovalSubject(ACCESS_APP_KIND, name, {COMPARED: {"before": fronts, "after": left}})


@waits_for_a_person(every_call)
@measured_by(_name_measured)
@transaction.atomic
def remove_access_name(
    command: OperationCommand, *, consented: Consented, current_slug: str
) -> ResourceSaved | OperationAsked:
    """Take a name nothing routes off every Access application that names it."""

    name = normalized_hostname(current_slug)
    if answers_at(name):
        raise PolicyError("Something answers at that name, so its Access applications keep it.")
    naming = _naming(name)
    if not naming:
        raise RecordNotFound("No Access application HQ reads names that name.")
    answers = []
    for record in naming:
        held = (
            ManagedResource.objects.filter(
                kind=ACCESS_NAMES_KIND, spec__account_id=record.get("account_id"), spec__app_id=record.get("id")
            )
            .values_list("spec__removed", flat=True)
            .first()
        )
        # A removal still waiting keeps only the names nothing answers at now.
        removed = sorted({*(each for each in held or () if not answers_at(each)), name})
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
            "slug",
            target_label="Worker",
            target_help="The Worker, by its script name.",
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
            "slug",
            target_label="Name",
            target_help="The hostname to take off its Access applications.",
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
