"""Whether a run of a playbook can be asked now, and what a page says of the
run in its way: the one verdict every stage of a run asks, from the press a
page draws to the queueing of the run (``automation_runs``). With it, the
inputs a playbook's form opens on: a finding's current, authorized ones, or
a run's own for Run again."""

from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import TypeAdapter, ValidationError

lazy from hq.domains.control_plane.models import OPERATION_LAPSE, UNENDED, ManagedResource, OperationRequest
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND

from .integration_specs import Named, Refused
from .projection import projected
from .record_errors import PolicyError, RecordNotFound, worded
from .security import Principal
lazy from . import automation_adoption, automation_runs
lazy from .automation_manifest import OperationManifest
lazy from .automation_runs import (
    AGAIN,
    CHECK,
    capability_name,
    claimant,
    operation_registry,
    pinned,
    resource_key,
    run_title,
)
lazy from .cadence import automation_standing
lazy from .display_words import Code
lazy from .findings.derived import estate_findings, finding_key, rule_of
lazy from .findings.rules import rule_for
lazy from .findings.steps import Press
lazy from .labels import lower_first, say, short_run
lazy from .moments import moment, since_when
lazy from .playbook_reach import reached, resolved_hosts
lazy from .resource_operations import serialize_operation
lazy from .tone import Phrase
lazy from .ui import agreed
lazy from .work_runs import WorkRun, holder_cancel, run_rows, run_url, seen_as_runs

if TYPE_CHECKING:
    from .findings.model import LookInto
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
    finding: str = "",
    asker: Principal | None = None,
    own: Collection[OperationRequest] = (),
) -> Refused | None:
    """Why a run of ``manifest`` on ``hosts`` would be refused now, None
    where it would run: the one verdict its press, its held request, its
    Approve and its queueing each ask (docs/Architecture.md, "Running a
    playbook"). Raises every refusal but the run in its way, the one that
    settles by itself, where a run of the work it carries on (``own``) is
    never in its own way; the finding, which ``asker`` must see offer it, is
    asked last, since its offer's own press, drawn with no asker, asks the rest."""

    asked = resolved_hosts(manifest, tuple(hosts))
    reached(manifest, asked)
    record = _stored(resource_key(manifest.id))
    if record is None or not _pins(record, manifest):
        raise PolicyError(CHANGED)
    if untaken := automation_standing(claimant(manifest.privilege)).cannot("run"):
        raise PolicyError(untaken)
    if not record.enabled:
        raise PolicyError("This playbook is switched off in HQ.")
    if (holder := _holding(record.key, list(asked), own)) is not None:
        return Refused(IN_WAY, settles=True, details=_held_by(holder, record.key, list(asked)))
    if finding and asker is not None:
        finding_run(capability_name(manifest.id), finding, asker)
    return None


def runnable(manifest: OperationManifest, hosts: Iterable[str]) -> None:
    """Refuse what ``run_verdict`` refuses, the run in its way included: what
    a handler asks again under its transaction before it queues what leads to
    the run, so a press drawn offered and then raced still refuses."""

    if (in_way := run_verdict(manifest, hosts)) is not None:
        raise PolicyError(IN_WAY, details=in_way.details)


def adopted_record(manifest: OperationManifest) -> ManagedResource:
    """The procedure's record, locked, as the adopted catalog pins ``manifest``;
    refused where it does not, as after an adoption that moved it. Read, never
    written: adoption writes it (``automation_adoption.derive_records``)."""

    resource = ManagedResource.objects.select_for_update().filter(key=resource_key(manifest.id)).first()
    if resource is None or not _pins(resource, manifest):
        raise PolicyError(CHANGED)
    return resource


@projected
def _stored(key: str) -> ManagedResource | None:
    """A procedure's record, read once for every press a page weighs."""

    return ManagedResource.objects.filter(key=key).first()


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
    it first (``controller.release_lapsed``)."""

    return tuple(
        seen_as_runs(OperationRequest.objects.select_related("resource").prefetch_related("hosts"))
        .filter(
            action=OperationRequest.Action.RUN,
            state__in=UNENDED,
        )
        .exclude(OPERATION_LAPSE.q(timezone.now()))
        .order_by("created_at", "pk")
    )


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


def run_refused(manifest: OperationManifest, named: Named, asker: Principal | None) -> Refused | None:
    """``run_verdict`` of a call of ``manifest``'s run (``refused_when``): on
    the machines it names, or those of the run it asks again (``AGAIN``'s
    press), started from the finding it names; None for a press that names
    none yet, whose form chooses them."""

    if not isinstance(named, Mapping):
        return None
    again = named.get(AGAIN)
    hosts = (
        tuple(run_again(capability_name(manifest.id), str(again)).get("hosts", ()))
        if again
        else named.get("hosts") or ()
    )
    if not hosts:
        return None
    finding = str(named.get("finding") or "")
    return run_verdict(manifest, hosts if isinstance(hosts, tuple) else (hosts,), finding=finding, asker=asker)


def run_in_way(
    manifest: OperationManifest, hosts: Iterable[str], own: Collection[OperationRequest] = ()
) -> HeldWords | None:
    """Why a run of ``manifest`` on ``hosts`` asked now would be refused for
    another run waiting or working (``_holding``), as a page says it; None when
    none is in its way, so a page offers no press it refuses. A run of the
    work it would carry on (``own``) is never in its own way: that work's
    standing says it."""

    asked, key = list(hosts), resource_key(manifest.id)
    holder = _holding(key, asked, own)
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


def passed_preview(operation_id: str) -> OperationRequest:
    with suppress(ValueError, DjangoValidationError):
        found = OperationRequest.objects.filter(pk=operation_id, action=OperationRequest.Action.RUN).first()
        if found is not None and (found.input or {}).get(CHECK) is True:
            if found.state != OperationRequest.State.SUCCEEDED:
                raise PolicyError("Only a preview that passed is applied.")
            return found
    raise RecordNotFound("No preview has that id.")


def outdated(asked: Mapping[str, Any]) -> bool:
    """Whether a preview that ran as ``asked`` is no longer its playbook's:
    the playbook was adopted at another revision since, as Terraform refuses
    a saved plan whose state moved (``OUTDATED``). What its Apply, its held
    request and its way on a head each ask."""

    manifest = operation_registry().get(str(asked.get("operation", "")))
    return manifest is None or manifest.revision != asked.get("revision")


def applicable(operation_id: str) -> OperationRequest:
    """The passed preview ``operation_id`` names, refused once it is no longer
    its playbook's (``outdated``): what its Apply's press and its handler,
    under its transaction, each ask."""

    preview = passed_preview(operation_id)
    if outdated(preview.input or {}):
        raise PolicyError(OUTDATED)
    return preview


def apply_refused(named: Named, asker: Principal | None) -> Refused | None:
    """Why applying the preview ``named`` names would be refused now: one that
    is no passed preview or no longer its playbook's (``applicable``), and
    what its run's own verdict refuses (``run_verdict``)."""

    operation = named.get("operation_id") if isinstance(named, Mapping) else None
    if not operation:
        return None
    asked = applicable(str(operation)).input or {}
    return run_verdict(operation_registry()[str(asked["operation"])], asked.get("hosts") or (), asker=asker)


def finding_run(capability: str, key: str, principal: Principal) -> dict[str, Any]:
    """The values a finding's fix or investigation fills its playbook's form
    with, only while this reader's finding offers that command: a key that
    names no finding the reader sees is a missing record, and a finding that
    does not offer the run refuses it as it stands."""

    rule = rule_of(key)
    standing = estate_findings(principal=principal, rule=rule) if rule_for(rule) is not None else ()
    finding = next((each for each in standing if finding_key(each) == key), None)
    if finding is None:
        raise RecordNotFound("No finding you can see has that key.")
    if automation_runs.runs_procedure(capability):
        for link in (*finding.offers, *(step.link for step in finding.steps if isinstance(step, Press))):
            query = parse_qs(urlsplit(link.url).query)
            if link.capability == capability and not link.refusal and query.get("finding") == [key]:
                return _investigation_fields(capability, query["hosts"], finding.look_into)
    raise PolicyError("That finding does not offer this run now, so nothing ran.")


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


def _investigation_fields(capability: str, hosts: list[str], look_into: LookInto) -> dict[str, Any]:
    initial: dict[str, Any] = {"hosts": hosts}
    manifest = next(
        (
            each
            for each in automation_runs.operation_registry().values()
            if automation_runs.capability_name(each.id) == capability
        ),
        None,
    )
    declared = manifest.input_type.model_fields if manifest else {}
    for name, value in look_into.inputs.items():
        if field := declared.get(name):
            with suppress(ValidationError):
                initial[f"parameters.{name}"] = TypeAdapter(field.rebuild_annotation()).validate_python(
                    value, strict=True
                )
    return initial
