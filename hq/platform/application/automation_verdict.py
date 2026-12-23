"""Whether a run of a playbook can be asked now, and what a page says of the
run in its way: the one verdict every stage of a run asks, from the press a
page draws to the queueing of the run (``automation_runs``). With it, the
inputs a playbook's form opens on: a finding's current, authorized ones, or
a run's own for Run again."""

from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.text import get_text_list

lazy from hq.domains.control_plane.models import (
    OPERATION_LAPSE,
    UNENDED,
    ManagedResource,
    OperationRequest,
    OperationState,
)
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

from .checks import Need, asks
from .integration_specs import Refused
from .projection import projected
from .record_errors import PolicyError, worded
from .security import Principal
lazy from . import automation_adoption, automation_runs
lazy from .automation_manifest import OperationManifest
lazy from .automation_runs import (
    AGAIN,
    CHECK,
    capability_name,
    claimant,
    manifest_of,
    operation_registry,
    pinned,
    resource_key,
    run_title,
)
lazy from .cadence import automation_standing
lazy from .controller import put_back
lazy from .derivations import as_of
lazy from .display_words import Code
lazy from .labels import lower_first, say, short_run
lazy from .moments import moment, since_when
lazy from .playbook_reach import reached, resolved_hosts
lazy from .resource_operations import serialize_operation
lazy from .tone import Phrase
lazy from .ui import agreed
lazy from .work_runs import WorkRun, holder_cancel, run_rows, run_url

if TYPE_CHECKING:
    from .pages import PageAction


# Said where a playbook's record no longer pins the playbook adopted now.
CHANGED = worded("The playbook changed since this was asked for. Ask again.")
IN_WAY = worded(
    "Another run is using this playbook or one of these machines; details.holding is that run. Ask again once it ends."
)
# Said of a preview whose playbook was adopted at another revision since it ran.
OUTDATED = worded("The playbook changed after this preview, so it is not applied.")


def run_verdict(
    manifest: OperationManifest,
    hosts: Iterable[str],
    *,
    own: Collection[OperationRequest] = (),
) -> Refused | None:
    """Why a run of ``manifest`` on ``hosts`` would be refused now, None
    where it would run: the one verdict its press, its held request, its
    Approve and its queueing each ask (docs/Architecture.md, "Running a
    playbook"). Raises every refusal but the run in its way, the one that
    settles by itself, where a run of the work it carries on (``own``) is
    never in its own way, since that work's standing says it."""

    asked = resolved_hosts(manifest, tuple(hosts))
    reached(manifest, asked)
    record = _records().get(resource_key(manifest.id))
    if record is None or not _pins(record, manifest):
        raise PolicyError(CHANGED)
    if untaken := automation_standing(claimant(manifest.privilege)).cannot("run"):
        raise PolicyError(untaken)
    if not record.enabled:
        raise PolicyError("This playbook is switched off in HQ.")
    if (holder := _holding(record.key, list(asked), own)) is not None:
        return Refused(IN_WAY, settles=True, details=_held_by(holder, record.key, list(asked)))
    return None


def runnable(manifest: OperationManifest, hosts: Iterable[str]) -> None:
    """``run_verdict`` raised whole, as a handler asks it again under its transaction."""

    if (in_way := run_verdict(manifest, hosts)) is not None:
        raise PolicyError(IN_WAY, details=in_way.details, settles=True)


def adopted_record(manifest: OperationManifest) -> ManagedResource:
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


def _pins(resource: ManagedResource, manifest: OperationManifest) -> bool:
    return resource.kind == OPERATION_KIND and resource.spec == pinned(manifest)


def _holding(key: str, hosts: list[str], apart: Collection[OperationRequest] = ()) -> OperationRequest | None:
    """A run waiting or working on the procedure ``key`` names, else the oldest
    on any of these hosts, ``apart`` from those given.

    One run per procedure is also the database's rule
    (``one_active_operation_per_resource_action``); one writer per host is
    this, read where no other writer commits before the run it queues, its
    lapsed claims ended first (``controller.release_lapsed``).
    """

    active = [run for run in _active() if run not in apart]
    same = next((run for run in active if run.resource is not None and run.resource.key == key), None)
    return same or next((run for run in active if _machines(run) & set(hosts)), None)


@projected
def _active() -> tuple[OperationRequest, ...]:
    """Every run waiting or working, oldest first, read once for every press a
    page weighs; one whose lease ran out holds nothing, since the next ask ends
    it first (``controller.release_lapsed``), unless that puts it back to wait."""

    unended = tuple(
        OperationRequest.objects.select_related("resource")
        .prefetch_related("hosts")
        .filter(
            action=OperationRequest.Action.RUN,
            state__in=UNENDED,
        )
        .order_by("created_at", "pk")
    )
    now = as_of(OPERATION_LAPSE, unended)
    return tuple(run for run in unended if not OPERATION_LAPSE.holds(run, now) or put_back(run))


@projected
def _active_rows() -> dict[str, WorkRun]:
    return {row.id: row for row in run_rows(_active())}


def _machines(run: OperationRequest) -> set[str]:
    return {each.host for each in run.hosts.all()}


def _held_by(holder: OperationRequest, key: str, hosts: list[str]) -> dict[str, Any]:
    """What a refusal says of the run in the way: the run, the machines it is
    on, and the asked machines it holds, none when it is this playbook's own
    run, so a page can say which of the two is held (``held_words``)."""

    machines = sorted(_machines(holder))
    own = holder.resource is not None and holder.resource.key == key
    shared = [] if own else sorted(set(machines) & set(hosts))
    return {
        # Every run in the way is read as a row of work at once, however many presses a page weighs.
        "holding": serialize_operation(holder, _active_rows().get(str(holder.pk))),
        "playbook": str((holder.input or {}).get("operation", "")),
        "machines": machines,
        "shared": shared,
    }


def asked_on(manifest: OperationManifest, named: Mapping[str, Any]) -> tuple[str, ...]:
    """The machines a run of ``manifest`` names, or those of the run it asks
    again (``AGAIN``'s press); none for a press whose form chooses them."""

    if again := named.get(AGAIN):
        return tuple(run_again(capability_name(manifest.id), str(again)).get("hosts", ()))
    hosts = named.get("hosts") or ()
    return hosts if isinstance(hosts, tuple) else (hosts,)


def run_in_way(manifest: OperationManifest, hosts: Iterable[str]) -> HeldWords | None:
    """Why a run of ``manifest`` on ``hosts`` asked now would be refused for
    another run waiting or working (``_holding``), as a page says it; None when
    none is in its way, so a page offers no press it refuses."""

    asked, key = list(hosts), resource_key(manifest.id)
    holder = _holding(key, asked)
    return held_words(_held_by(holder, key, asked)) if holder is not None else None


@dataclass(frozen=True, slots=True)
class HeldWords:
    """A refused run's reason in a page's words, where the run in its way is
    shown, and the few words a control line links to it by (``waits``)."""

    sentence: str
    href: str
    waits: str = ""
    link: str = "See that run"
    # The button that cancels that run, for a reader who may cancel it now.
    cancel: PageAction | None = None


def held_words(details: object, principal: Principal | None = None) -> HeldWords | None:
    """What a page says of the run a refusal names in ``details`` (``_held_by``):
    which playbook it runs, on which machines, in what state and since when,
    and whether this playbook or a machine is what it holds, with the button
    that cancels it where ``principal`` may. None for a refusal that names no
    run in the way."""

    if not isinstance(details, dict) or not isinstance(details.get("holding"), dict):
        return None
    holding = details["holding"]
    playbook = str(details.get("playbook") or "")
    title = Phrase(run_title(playbook, automation_adoption.playbook_titles()))
    stands = Phrase(lower_first(str(holding["state_label"])))
    asked_at = moment(holding.get("created_at"))
    # Its age is worded afresh each time it is read (``labels.say``).
    since = since_when(asked_at) if asked_at else Phrase("since it was asked")
    machines = Code(get_text_list([str(host) for host in details.get("machines") or ()], "and"))
    shared = [str(host) for host in details.get("shared") or ()]
    if shared:
        busy = Phrase(agreed(len(shared), "is", "are"))
        named = Code(get_text_list(shared, "and"))
        sentence = say(t"{named} {busy} busy with a run of “{title}”, {stands} {since}. Ask again once that run ends.")
    else:
        sentence = say(t"“{title}” already has a run on {machines}, {stands} {since}. Ask again once that run ends.")
    return HeldWords(
        sentence,
        run_url(str(holding["id"])),
        f"Waiting on {short_run(holding['id'])}",
        cancel=holder_cancel(holding, principal),
    )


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


def _applies(preview: OperationRequest) -> None:
    asked = preview.input or {}
    runnable(operation_registry()[str(asked["operation"])], asked.get("hosts") or ())


# What a preview must be to be applied, in the order it is refused.
APPLICABLE: Final = (
    Need(
        "preview-passed",
        lambda preview: preview.state == OperationState.SUCCEEDED,
        "Only a preview that passed is applied",
    ),
    Need("preview-current", lambda preview: not outdated(preview.input or {}), OUTDATED),
    Need("run-free", asks(_applies), "Its playbook cannot run now"),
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
            parameters = {} if automation_runs.CHECK in asked else asked.get("parameters") or {}
            return {
                "hosts": list(asked.get("hosts") or ()),
                **{f"parameters.{name}": value for name, value in parameters.items()},
            }
    return {}
