"""Whether a run of a playbook can be asked now: the one verdict every stage
of a run asks, from the press a page draws to the queueing of the run
(``automation_runs``). Beside it, the turn a queued run waits for, held as it
is claimed (``controller.claimable``), and whether it may still start once
that comes. With them, the inputs a playbook's form opens on: a finding's
current, authorized ones, or a run's own for Run again."""

from collections.abc import Iterable, Mapping
from contextlib import suppress
from typing import Any, Final

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils.text import get_text_list

lazy from hq.domains.control_plane.models import (
    TAKES_ITS_TURN,
    UNENDED,
    ManagedResource,
    OperationHost,
    OperationRequest,
    OperationState,
)
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

from .checks import Need
from .effects import Effect
from .host_recap import Changes, InSync, NotTold, would_change
from .projection import projected
from .record_errors import PolicyError, worded
from .security import asker_now
lazy from . import automation_runs
lazy from .automation_heads import acted, replaced
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import (
    AGAIN,
    capability_name,
    claimant,
    manifest_of,
    pinned,
    resource_key,
)
lazy from .cadence import AUTOMATION_WORK, automation_standing
lazy from .capabilities import command_spec
lazy from .capability_policy import standing
lazy from .claims import QUEUE_ORDER, before_it
lazy from .display_words import Code
lazy from .head_rejection import rejection
lazy from .labels import say
lazy from .machines import machine_index
lazy from .playbook_reach import reached, resolved_hosts
lazy from .quoted import Quoted
lazy from .resource_operations import acting_for
lazy from .run_evidence import CHECK

# Said where a playbook's record no longer pins the playbook adopted now.
CHANGED = worded("The playbook changed since this was requested. Request it again.")
# Said of a preview whose playbook was adopted at another revision since it ran.
OUTDATED = worded("The playbook changed. Preview it again.")


def runnable(manifest: AdoptedProcedure, hosts: Iterable[str]) -> None:
    """Refuse a run of ``manifest`` on ``hosts`` that could not run now: the
    one verdict its press, its held request, its Approve and its queueing
    each ask (docs/Architecture.md, "Running a playbook"). One whose playbook
    or machine is busy is queued for its turn (``waits_its_turn``)."""

    reached(manifest, resolved_hosts(manifest, tuple(hosts)))
    startable(manifest)


def startable(manifest: AdoptedProcedure) -> None:
    """Refuse a run of ``manifest`` that could start on no machine now."""

    record = _records().get(resource_key(manifest.id))
    if record is None or not _pins(record, manifest):
        raise PolicyError(CHANGED)
    if untaken := automation_standing(claimant(manifest.privilege)).cannot("run"):
        raise PolicyError(untaken)
    if not record.enabled:
        raise PolicyError("This playbook is disabled in HQ.")


def adopted_record(manifest: AdoptedProcedure) -> ManagedResource:
    """The procedure's record, locked, as the adopted catalog pins ``manifest``;
    refused where it does not, as after an adoption that moved it. Read, never
    written: adoption writes it (``automation_adoption.derive_records``)."""

    resource = ManagedResource.objects.select_for_update().filter(key=resource_key(manifest.id)).first()
    if resource is None or not _pins(resource, manifest):
        raise PolicyError(CHANGED)
    return resource


@projected
def _records() -> dict[str, ManagedResource]:
    """Every procedure's record by its key, read once for every press a page weighs."""

    return {each.key: each for each in ManagedResource.objects.filter(kind=OPERATION_KIND)}


def _pins(resource: ManagedResource, manifest: AdoptedProcedure) -> bool:
    return resource.kind == OPERATION_KIND and resource.spec == pinned(manifest)


def asked_on(manifest: AdoptedProcedure, named: Mapping[str, Any]) -> tuple[str, ...]:
    """The machines a run of ``manifest`` names, or those of the run it asks
    again (``AGAIN``'s press); none for a press whose form chooses them."""

    if again := named.get(AGAIN):
        return tuple(run_again(capability_name(manifest.id), str(again)).get("hosts", ()))
    hosts = named.get("hosts") or ()
    return hosts if isinstance(hosts, tuple) else (hosts,)


# What holds a run whose turn has not come, until ``behind`` names the run ahead.
BEHIND: Final = "Runs after another run."


def waits_its_turn(stopped: Q) -> Q:
    """The queued runs whose turn has not come, so two that share a playbook
    or a machine are never under way at once, where the brakes hold what
    ``stopped`` finds (``held_askers``)."""

    return Q(action__in=TAKES_ITS_TURN) & Q(Exists(_ahead(stopped)))


def _at_worker() -> QuerySet[OperationRequest]:
    return OperationRequest.objects.filter(action=OperationRequest.Action.RUN, state=OperationState.CLAIMED)


def waits_for_worker() -> Q:
    """The playbook worker's queued work while a run is under way: it works
    each profile's queue in turn, one operation at a time, so a claim takes
    any of it only once that run ends."""

    return Q(action__in=AUTOMATION_WORK) & Q(Exists(_at_worker()))


def next_ahead(stopped: Q) -> Coalesce:
    """The run each waiting one is behind: of those it waits its turn for, the
    one under way, else the one a claim takes next (``QUEUE_ORDER``); else the one its worker is at."""

    turn = _ahead(stopped).order_by(F("claimed_at").asc(nulls_last=True), *QUEUE_ORDER)
    return Coalesce(*(Subquery(each.values("pk")[:1]) for each in (turn, _at_worker().order_by("claimed_at", "pk"))))


def behind(run: OperationRequest) -> str:
    """What a page says of a run waiting for ``run``, beside a mark that says it waits."""

    machines = Code(get_text_list([str(host) for host in run.input.get("hosts") or (run.input["server"],)], "and"))
    return say(t"Runs after “{Quoted(run.title)}” on {machines}.")


def changes_its_machines() -> Q:
    """A publish, and a run that is no preview of a playbook that changes something."""

    changing = Q(resource__spec__effect__in=[each.value for each in Effect if each.changes])
    return Q(action=OperationRequest.Action.PUBLISH) | (changing & ~Q(input__has_key=CHECK))


@projected
def changing_hqs_machine() -> OperationRequest | None:
    """The run under way that changes the machine HQ runs on, if one is: as it
    ends it asks for all HQ reads there (``automation_runs.read_moved``)."""

    changing = OperationRequest.objects.filter(
        changes_its_machines(), action=OperationRequest.Action.RUN, state=OperationState.CLAIMED
    )
    on = OperationHost.objects.filter(operation__in=changing).select_related("operation__resource")
    return next((each.operation for each in on if (machine := machine_index().of(each.host)) and machine.runs_hq), None)


def _ahead(stopped: Q) -> QuerySet[OperationRequest]:
    """The runs the outer queued run waits for: each that shares its playbook
    or a machine, claimed or before it in the queue. One that waits counts,
    or later runs would pass a run of several machines for ever; one whose
    asker is ``stopped`` does not, since nothing says when it runs. A server's
    publish and a run wait for each other only where both change the machine."""

    # Two levels out is the run that waits. One is the run ahead, which shares its own machines with itself.
    mine = OperationHost.objects.filter(operation=OuterRef(OuterRef("pk"))).values("host")
    shares = Q(resource=OuterRef("resource")) | Q(hosts__host__in=mine)
    ahead = Q(state=OperationState.CLAIMED) | (Q(state=OperationState.QUEUED) & before_it() & ~stopped)
    changes = changes_its_machines()
    waits = OperationRequest.objects.filter(changes, pk=OuterRef(OuterRef("pk")))
    clash = Q(action=OuterRef("action")) | (changes & Q(Exists(waits)))
    return OperationRequest.objects.filter(shares, ahead, clash, action__in=TAKES_ITS_TURN).exclude(pk=OuterRef("pk"))


def run_overtaken(operation: OperationRequest) -> str:
    """Why the queued run ``operation`` may no longer start now that its turn
    came: its playbook was adopted at another revision than it is bound to, or
    whoever asked may not run it now. "" when it may, and for any other work."""

    if operation.action != OperationRequest.Action.RUN:
        return ""
    manifest = manifest_of(operation.input)
    if manifest is None or outdated(operation.input):
        return CHANGED
    asker = asker_now(acting_for(operation))
    if standing(command_spec(capability_name(manifest.id)), asker, None) is None:
        return "The requester can no longer run this playbook."
    return ""


def preview_of(named: Mapping[str, Any]) -> OperationRequest | None:
    """The preview ``named`` names, or None."""

    with suppress(ValueError, DjangoValidationError):
        found = OperationRequest.objects.filter(
            pk=str(named.get("operation_id") or ""), action=OperationRequest.Action.RUN
        ).first()
        return found if found is not None and (found.input or {}).get(CHECK) is True else None
    return None


def outdated(asked: Mapping[str, Any]) -> bool:
    """Whether a preview that ran as ``asked`` is no longer its playbook's:
    the playbook was adopted at another revision since, as Terraform refuses
    a saved plan whose state moved (``OUTDATED``). What its Apply, its held
    request and its way on a head each ask."""

    manifest = manifest_of(asked)
    return manifest is None or manifest.revision != asked.get("revision")


def told(preview: OperationRequest) -> InSync | Changes | NotTold:
    """What ``preview``, which passed, says would change."""

    return would_change(preview)


# What a preview must be to be applied, in the order it is refused; whether
# its run could run now is that run's own answer (``automation_runs.running``).
APPLICABLE: Final = (
    Need("preview-ended", lambda preview: preview.state not in UNENDED, "This preview is still running"),
    Need(
        "preview-passed",
        lambda preview: preview.state == OperationState.SUCCEEDED,
        "This preview did not pass, so it can't be applied",
    ),
    Need("preview-current", lambda preview: not outdated(preview.input or {}), OUTDATED),
    Need(
        "preview-newest",
        lambda preview: not replaced(preview),
        "A newer preview replaced this one",
    ),
    Need(
        "preview-changes",
        lambda preview: not isinstance(told(preview), InSync),
        "This preview found nothing to change",
    ),
)
# What it must be to be rejected: what could be applied, and was not.
REJECTABLE: Final = (
    *APPLICABLE,
    Need("preview-unrejected", lambda preview: rejection(preview) is None, "This preview was already rejected"),
    Need("preview-unapplied", lambda preview: acted(preview) is None, "This preview was already applied"),
)


def run_again(capability: str, run_id: str) -> dict[str, Any]:
    """What Run again fills the playbook's form with from the run ``run_id``
    of it: its machines, and its parameters only where it acted, so a
    preview's inputs never fill a run that acts. Empty for any other run."""

    # An id that is no UUID names no run.
    with suppress(DjangoValidationError):
        run = OperationRequest.objects.filter(pk=run_id, action=OperationRequest.Action.RUN).first()
        asked = (run.input or {}) if run is not None else {}
        if asked and automation_runs.capability_name(str(asked.get("operation", ""))) == capability:
            parameters = {} if CHECK in asked else asked.get("parameters") or {}
            return {
                "hosts": list(asked.get("hosts") or ()),
                **{f"parameters.{name}": value for name, value in parameters.items()},
            }
    return {}
