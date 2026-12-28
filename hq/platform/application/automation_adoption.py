"""Adopting a proposal: one scanned commit of the automation source becomes the
catalog HQ runs procedures from, once an operator agrees.

How a commit is judged, what is refused and how an adoption reaches every
process: docs/Architecture.md, "Adopting the playbooks". Adoption is a person's
act: ``adopt_playbooks`` is held only at the operator's own interfaces
(``security.HELD_ONLY_AT``), so an agent's adoption is refused, never held.
"""

import json
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, Final, Literal, NamedTuple, TypedDict

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from pydantic import (
    Field,
    Strict,
    TypeAdapter,
)

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal
from hq.platform.core.digests import digest
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.platform.core.attribution import hqs_own, own_operation
lazy from hq.platform.core.audit import say_on_delete
lazy from hq.platform.core.database import delete_by_rows

from . import automation_sources
from .answer_fields import CallMessage
from .automation_procedures import (
    VARIABLES,
    AdoptedProcedure,
    Unadoptable,
    alike_ids,
    alike_words,
    judged_procedures,
)
from .checks import Need, asks
from .command_fields import Describe, RequiredText
from .command_target import Addressed
from .contracts import Effect
from .integration_specs import CapabilitySpec
from .projection import projected, projection_scope, read_once
from .quoted import Quoted
from .record_errors import PolicyError, RecordNotFound
from .records.fields import RecordId
from .security import Capability, Principal, internal_principal
lazy from . import agent_registry
lazy from .app_release_runs import pulls
lazy from .approval_review import SUMMARY
lazy from .automation_heads import preview_heads
lazy from .automation_runs import (
    READS,
    pinned,
    queue_read,
    reads,
    resource_key,
    run_authority,
)
lazy from .capabilities import command_spec
lazy from .capability_policy import permit
lazy from .card_items import Answer
lazy from .entity_links import declared_link
lazy from .findings.rules import rule_for
lazy from .infrastructure import ManagedResourceCommand, save_sourced
lazy from .labels import dotted, lower_first, prose, short_commit
lazy from .payload_words import field_words
lazy from .playbook_about import access_words, terms
lazy from .playbook_reach import reachable
lazy from .resource_operations import acting_for
lazy from .run_evidence import wording
lazy from .security import consenter, held_now
lazy from .tone import Phrase, Tone
lazy from .ui import counted, ended

ADOPT = "automation.source.adopt"
# Adopt's words for every change that waits while some of them HQ can't adopt.
ADOPTABLE = "adoptable"
REJECT = "automation.source.reject"
# What a playbook HQ can't adopt is, at a glance, on its row of a comparison.
CANT_ADOPT = "HQ can't adopt it"
# The kinds of a path a proposal may carry and still be adopted. A
# configuration or a plugin directory is code no procedure's review reads.
REFUSED_KINDS = {
    "config": "an ansible.cfg, which changes how every playbook runs",
    "plugins": "a plugins directory, whose code runs with every playbook",
}
# Why a refusal's details.refused is what to read.
REFUSED: Final = "This can't be adopted; details.refused lists why. Fix it in the repository; HQ scans the push."


_ADOPTED = TypeAdapter(tuple[AdoptedProcedure, ...])

# ---------------------------------------------------------------- the catalog


@dataclass(frozen=True)
class _Known:
    digest: str
    procedures: Mapping[str, AdoptedProcedure] = frozendict()


class _ThisProcess:
    """The catalog this process builds its commands from: None until it first
    reads one, then what its newest read found."""

    known: _Known | None = None


_THIS_PROCESS = _ThisProcess()


def generation() -> str:
    """The digest of the catalog this process builds its commands from, or ""
    before any adoption: what it last read, read now the first time.

    A request served (``served``) catches up on its first read, so a process
    builds its commands from an adoption another process made at its next
    request that needs them, and one request is served from one catalog.
    """

    pending = _UNCHECKED.get()
    if pending is not None and not pending[0]:
        pending[0] = True
        return catch_up()
    known = _THIS_PROCESS.known
    return known.digest if known is not None else catch_up()


def held() -> str:
    """The digest of the catalog this process last read, "" before its first
    read, asking the database nothing: for what is the same in every
    generation (``integrations.held_graph``)."""

    known = _THIS_PROCESS.known
    return known.digest if known is not None else ""


# Set by a request's door: whether this request has read the newest catalog yet.
_UNCHECKED: ContextVar[list[bool] | None] = ContextVar("hq_adopted_catalog_checked", default=None)


@contextmanager
def served() -> Iterator[None]:
    """Serve one web request (a page or an API call) from the catalog
    adopted now: its first read of the generation reads the newest, and a
    request that builds no command reads nothing."""

    with _UNCHECKED.set([False]):
        yield


def catch_up() -> str:
    """Read the newest catalog now, and build this process's commands from it
    once it is another: in a web request served, at each MCP tool call, once
    an adoption commits, and for a seed, which adopts inside a transaction
    that has not committed."""

    digest = _newest_digest()
    known = _THIS_PROCESS.known
    if known is None or known.digest != digest:
        _THIS_PROCESS.known = _load(digest)
    return digest


def forget() -> None:
    """Start this process again from no catalog, as a test does, without a
    read: the next request's door reads the database."""

    _THIS_PROCESS.known = _Known("")


def _newest_digest() -> str:
    try:
        return AdoptedCatalog.objects.values_list("digest", flat=True).first() or ""
    except DatabaseError:
        # Composed before the database is migrated (a system check, a
        # migration's own run), there is no catalog yet.
        return ""


@projected
def adopted() -> AdoptedCatalog | None:
    """The catalog HQ runs from now, or None before any adoption: read once
    for every part of a page that names it."""

    return AdoptedCatalog.objects.first()


def scan_result(pk: int | None = None) -> SourceProposal | None:
    """The scan result ``pk``, or the newest when none is named; None when HQ
    holds no such one. Read once for every part of a page that names it."""

    newest = read_once("automation.scan_result", SourceProposal.objects.order_by("-pk").first)
    if pk is None or (newest is not None and newest.pk == pk):
        return newest
    return read_once(f"automation.scan_result:{pk}", SourceProposal.objects.filter(pk=pk).first)


def scanned_files(revision: str) -> dict[str, str] | None:
    """Each file of ``revision`` by its object id, as its newest scan read
    it; None while HQ holds no scan of it."""

    def read() -> dict[str, str] | None:
        scans = SourceProposal.objects.filter(revision=revision).order_by("-pk")
        files = scans.values_list("files", flat=True).first()
        return None if files is None else {entry["path"]: entry["object"] for entry in files}

    return read_once(f"automation.scanned_files:{revision}", read)


def operation_registry(digest: str | None = None) -> Mapping[str, AdoptedProcedure]:
    """Each playbook of the catalog adopted with ``digest``, by id; of this
    process's generation when not given."""

    digest = generation() if digest is None else digest
    known = _THIS_PROCESS.known
    return (known if known is not None and known.digest == digest else _load(digest)).procedures


def _load(digest: str) -> _Known:
    catalog = AdoptedCatalog.objects.filter(digest=digest).first() if digest else None
    if catalog is None:
        return _Known(digest)
    return _Known(digest, frozendict((row.id, row) for row in adopted_procedures(catalog)))


def adopted_procedures(catalog: AdoptedCatalog) -> tuple[AdoptedProcedure, ...]:
    """``catalog``'s procedures, read as JSON, which the row is stored as: a
    list is a strict tuple there."""

    return _ADOPTED.validate_json(json.dumps(catalog.procedures))


# ------------------------------------------------------------ judging a commit


# What each list of a sidecar names, by what HQ has of it and the words for that.
_NAMES = (("fixes", "finding HQ raises"), ("investigates", "finding HQ raises"), ("readings", "reading HQ declares"))


def _undeclared(said: Any) -> list[str]:
    """Each finding rule and kind of reading a sidecar names that HQ has none of."""

    return [
        ended(f"Its sidecar's {field} names {name}, which is no {what}")
        for field, what in _NAMES
        if isinstance(said, dict) and isinstance(names := said.get(field), list)
        for name in names
        if isinstance(name, str) and (wording if field == "readings" else rule_for)(name) is None
    ]


def _does(effect: Effect) -> str:
    """What a procedure of ``effect`` does, in the words its command's page says it with."""

    return lower_first(effect.label)


def titles(procedures: Mapping[str, AdoptedProcedure]) -> dict[str, str]:
    """Each playbook by the title you read it by, with its id beside a title
    two of them share, so the two stay apart."""

    return _apart({key: procedure.title for key, procedure in procedures.items()})


def _apart(titled: Mapping[str, str]) -> dict[str, str]:
    shared = Counter(titled.values())
    # A key is the author's too (a sidecar's id or path), so the pair is still their words.
    return {key: title if shared[title] == 1 else Quoted(f"{title} ({key})") for key, title in titled.items()}


def playbook_titles(digest: str | None = None) -> dict[str, str]:
    """Each adopted playbook's title by its id, the name a person reads it and
    its runs by, at ``digest`` (this process's generation when not given)."""

    return titles(operation_registry(digest))


def _gains(before: AdoptedProcedure, after: AdoptedProcedure, named: str) -> list[str]:
    """How ``after``, read as ``named``, lets a run of the playbook do more than ``before`` did."""

    gained = []
    if before.hosts and (not after.hosts or set(after.hosts) - set(before.hosts)):
        gained.append(f"{named} can run on more machines.")
    if set(after.target_kinds) - set(before.target_kinds):
        gained.append(f"{named} can run on more types of record.")
    if after.effect.rank > before.effect.rank:
        gained.append(ended(f"{named} now {_does(after.effect)}, where before it {_does(before.effect)}"))
    if after.privilege and after.privilege != before.privilege:
        gained.append(ended(f"{named} gains {access_words(after.privilege)}"))
    if after.previews_head and not before.previews_head:
        gained.append(f"{named} is previewed at every new commit.")
    return gained


def _rereads(before: AdoptedProcedure, after: AdoptedProcedure) -> bool:
    """Whether ``after`` reads by other files than ``before`` did. A change to
    a machine is previewed and approved each time. A read runs with nobody
    asked again, so a change to its files that no person looked at could make
    it read anything its login can."""

    return not after.effect.changes and (before.files, before.shared) != (after.files, after.shared)


def _varied(before: Mapping[str, AdoptedProcedure], changes: Iterable[PlaybookChange]) -> list[str]:
    """The variables files that alone move ``changes``; none where a playbook, a role or a sidecar moves too."""

    varied: set[str] = set()
    for change in changes:
        was, now = before.get(change.key), change.procedure
        if was is None or now is None or not was.same(now.model_copy(update={"shared": was.shared})):
            return []
        varied |= {path for path, _name in was.shared.items() ^ now.shared.items()}
    return sorted(varied) if all({*VARIABLES} & {*path.split("/")} for path in varied) else []


def _widens(
    before: Mapping[str, AdoptedProcedure],
    after: Mapping[str, AdoptedProcedure],
    keys: Iterable[str],
    *,
    files: bool = True,
) -> list[str]:
    """Each way adopting the playbooks ``keys`` names, as ``after`` holds
    them, over ``before`` lets a run do more, its other ``files`` among them."""

    widens = []
    called = titles(after)
    for key in sorted(keys):
        procedure, was = after.get(key), before.get(key)
        if procedure is None:
            continue
        if was is None:
            if procedure.effect.changes or procedure.privilege is not None:
                widens.append(ended(f"{called[key]} is new, and it {_does(procedure.effect)}"))
            continue
        widens.extend(_gains(was, procedure, called[key]))
        if files and _rereads(was, procedure):
            widens.append(f"{called[key]} runs different files.")
    return widens


def _summary(procedure: AdoptedProcedure) -> str:
    """Its Effect, Runs on and Access, in the Playbooks table's words."""

    said = terms(procedure)
    return str(dotted(said["effect"], ", ".join(reachable(procedure)), said["access"]))


def _shown(procedure: AdoptedProcedure, named: str, other: AdoptedProcedure | None = None) -> dict[str, Any]:
    """A playbook as you compare it: ``named``, the name its group is headed
    by, and what it is at a glance, then each term in the words its command's
    page uses, and each file it reads that ``other``, what it is compared
    with, does not read as it is, by the commit it runs from."""

    files, others = ({**each.files, **each.shared} if each else {} for each in (procedure, other))
    return {
        SUMMARY: {"label": named, "value": _summary(procedure)},
        "runs_on": list(reachable(procedure)),
        **terms(procedure),
        "inputs": [field_words(name) for name in procedure.inputs],
        "files": {path: short_commit(procedure.revision) for path, name in files.items() if others.get(path) != name},
    }


type Change = Literal["added", "changed", "removed"]


@dataclass(frozen=True, slots=True)
class PlaybookChange:
    """One playbook a scan changes against the catalog adopted now, waiting
    for a person: the key its adoption and rejection name it by, its title,
    how it changes, as the change table's Status says it, and each reason HQ
    can't adopt it."""

    key: str
    title: str
    change: Change
    problems: tuple[str, ...] = ()
    # The playbook as adopting it would make it; None for one removed or one HQ can't adopt.
    procedure: AdoptedProcedure | None = None


@dataclass(frozen=True, slots=True)
class AdoptionPlan:
    """What adopting one proposal would do: each playbook it changes against
    the catalog adopted now, how that compares, and every reason HQ will not
    adopt it."""

    proposal: SourceProposal
    procedures: dict[str, AdoptedProcedure]
    # The catalog adopted now, by playbook.
    before: dict[str, AdoptedProcedure]
    # Each change that waits: neither adopted nor rejected, ordered by title.
    changes: tuple[PlaybookChange, ...]
    widens: tuple[str, ...]
    compared: dict[str, Any]
    # Every reason, the commit's own first, then each waiting playbook's by its sidecar.
    refused: tuple[str, ...] = ()
    # The commit's own reasons, which no playbook's row of ``compared`` carries.
    unplaced: tuple[str, ...] = ()
    # Each waiting playbook HQ can't adopt, by the name its row of ``compared`` has.
    unadoptable: tuple[str, ...] = ()


def _digest(catalog: Mapping[str, AdoptedProcedure]) -> str:
    return digest({"procedures": [catalog[key].model_dump(mode="json") for key in sorted(catalog)]})


def _commit_refusals(proposal: SourceProposal) -> list[str]:
    """Why HQ will not adopt the commit whatever its playbooks are."""

    refused = []
    if not proposal.verified or proposal.verification_reason != "valid":
        refused.append(f"GitHub did not verify the commit's signature ({proposal.verification_reason}).")
    return [*refused, *_carried(proposal)]


def _carried(proposal: SourceProposal) -> list[str]:
    """Why HQ will not adopt the commit for a file it carries."""

    return [
        ended(f"{path['path']} is {REFUSED_KINDS[path['kind']]}")
        for path in proposal.unpinned
        if path["kind"] in REFUSED_KINDS
    ]


def refusals(catalog: dict[str, Any]) -> tuple[str, ...]:
    """Every reason HQ would not adopt a commit a scan read (``catalog``, the
    bridge contract's ``SourceCatalog``), or each of its playbooks, with the
    catalog adopted now empty; all but its signature, which GitHub says of a
    commit only once it is pushed. A repository of playbooks checks its own
    commit with it before it merges (``tools/pipeline/check_playbooks.py``)."""

    proposal = automation_sources.proposal(catalog)
    _found, unadoptable = judged_procedures(proposal, _undeclared)
    return (
        *_carried(proposal),
        *(Quoted(f"{sidecar}: {problem}") for sidecar, found in unadoptable.items() for problem in found.problems),
    )


def _bound_as(before: AdoptedProcedure, after: AdoptedProcedure | None) -> AdoptedProcedure:
    """``before`` with each file ``after`` binds and it does not, as the
    commit it was adopted from holds it: one HQ came to know it reads is
    adopted already, and waits for nobody until a commit changes it."""

    joined = after.shared.keys() - before.shared.keys() - before.files.keys() if after is not None else set()
    held = (scanned_files(before.revision) if joined else None) or {}
    known = {path: held[path] for path in joined & held.keys()}
    return before.model_copy(update={"shared": before.shared | known}) if known else before


def _changes(
    before: Mapping[str, AdoptedProcedure],
    after: Mapping[str, AdoptedProcedure],
    unadoptable: Mapping[str, tuple[str, Unadoptable]],
    called_before: Mapping[str, str],
    called_after: Mapping[str, str],
) -> list[PlaybookChange]:
    """Each playbook whose adopted version the scan changes: one new, one
    changed, or one it no longer holds, and one HQ can't adopt by the key it
    is compared by (``unadoptable``, each by its sidecar)."""

    changes = [
        PlaybookChange(key, called_after[key], "added" if key not in before else "changed", procedure=procedure)
        for key, procedure in after.items()
        if key not in before or not before[key].same(procedure)
    ]
    changes.extend(
        PlaybookChange(
            key,
            called_after[key],
            "changed" if key in before else "added",
            tuple(Quoted(f"{sidecar}: {problem}") for problem in found.problems),
        )
        for sidecar, (key, found) in unadoptable.items()
    )
    placed = {key for key, _found in unadoptable.values()}
    changes.extend(
        PlaybookChange(key, called_before[key], "removed") for key in before if key not in after and key not in placed
    )
    return sorted(changes, key=lambda change: (change.title, change.key))


def judged(proposal_id: int) -> AdoptionPlan:
    """What adopting the proposal would do and how it compares with the
    catalog adopted now, each playbook HQ can't adopt on its own row with
    its problems, and a playbook a person rejected left as adopted;
    RecordNotFound for a proposal HQ no longer holds. In one projection, so
    each playbook's row shares what the others read."""

    with projection_scope():
        return _judged(proposal_id)


def _judged(proposal_id: int) -> AdoptionPlan:
    proposal = scan_result(proposal_id)
    if proposal is None:
        raise RecordNotFound("No scan result has that ID.")
    unplaced = _commit_refusals(proposal)
    procedures, unadoptable = judged_procedures(proposal, _undeclared)
    current = adopted()
    registry = operation_registry(current.digest) if current else {}
    before = {key: _bound_as(row, procedures.get(key)) for key, row in registry.items()}
    # A playbook HQ can't adopt is compared by its id where it declares one
    # no other row has, so it lines up with the playbook it would replace.
    keys, placed = set(procedures), {}
    for sidecar, found in unadoptable.items():
        placed[sidecar] = found.key if found.key not in keys else sidecar
        keys.add(placed[sidecar])
    called_before = titles(before)
    called_after = _apart(
        {
            **{key: procedure.title for key, procedure in procedures.items()},
            **{placed[sidecar]: found.title for sidecar, found in unadoptable.items()},
        }
    )
    rejected = set(proposal.rejected_playbooks)
    changes = tuple(
        change
        for change in _changes(
            before,
            procedures,
            {sidecar: (placed[sidecar], found) for sidecar, found in unadoptable.items()},
            called_before,
            called_after,
        )
        if change.key not in rejected
    )
    # What is compared leaves out a rejected playbook, on both sides.
    shown_before = {
        key: _shown(row, called_before[key], procedures.get(key)) for key, row in before.items() if key not in rejected
    }
    shown_after = {
        key: _shown(row, called_after[key], before.get(key)) for key, row in procedures.items() if key not in rejected
    }
    for sidecar, found in unadoptable.items():
        key = placed[sidecar]
        if key in rejected:
            continue
        # The playbook it would replace, as it stands, so only its problems move.
        standing = _shown(before[key], called_after[key]) if key in before else {}
        shown_after[key] = {
            **standing,
            SUMMARY: {"label": called_after[key], "value": CANT_ADOPT},
            "problems": list(found.problems),
        }
    waiting = {change.key for change in changes}
    return AdoptionPlan(
        proposal=proposal,
        procedures=procedures,
        before=before,
        changes=changes,
        widens=tuple(_widens(before, procedures, waiting)),
        compared={
            "before": {
                "commit": short_commit(current.revision) if current else "",
                "author": current.author if current else "",
                "procedures": dict(sorted(shown_before.items())),
            },
            "after": {
                "commit": short_commit(proposal.revision),
                "author": proposal.author,
                "procedures": dict(sorted(shown_after.items())),
            },
        },
        refused=(
            *unplaced,
            *(
                Quoted(f"{sidecar}: {problem}")
                for sidecar, found in unadoptable.items()
                if placed[sidecar] in waiting
                for problem in found.problems
            ),
        ),
        unplaced=tuple(unplaced),
        unadoptable=tuple(called_after[placed[sidecar]] for sidecar in unadoptable if placed[sidecar] in waiting),
    )


def plan(proposal_id: int, playbook: str = "") -> AdoptionPlan:
    """What adopting the proposal would do, or the refusal that lists every
    reason HQ will not adopt it: of the commit, then of ``playbook`` when one
    is named, else of every playbook whose change waits while none of them
    can be adopted."""

    planned = judged(proposal_id)
    named = next((change for change in planned.changes if change.key == playbook), None)
    if playbook:
        refused = (*planned.unplaced, *(named.problems if named else ()))
    else:
        adoptable = any(not change.problems for change in planned.changes)
        refused = planned.unplaced if adoptable or not planned.changes else planned.refused
    if refused:
        raise PolicyError(REFUSED, details={"refused": list(refused)})
    return planned


# ----------------------------------------------------------------- adopting


class Adopted(TypedDict):
    """What an adoption did: whether the adopted playbooks changed, and what runs may now do."""

    ok: Literal[True]
    adopted: Annotated[bool, Describe("False when nothing it names waited to be adopted.")]
    digest: Annotated[str, Describe("The digest that names the adopted playbooks.")]
    widened: Annotated[list[str], Describe("What runs may now do that they could not before.")]
    message: CallMessage


# A playbook as a change of a scan names it: its id, or its sidecar where two declare one id.
PlaybookKey = Annotated[RequiredText, Strict(), Field(max_length=200, title="Playbook")]

# The scan result a change of a scan is adopted or rejected from.
type ScanResult = Annotated[RecordId, Strict(), Describe("The scan result's ID.")]


@dataclass(frozen=True, slots=True)
class AdoptProposal:
    """The scan result to adopt, and the one playbook to adopt from it."""

    proposal: Annotated[ScanResult, Field(title="Scan result")]
    playbook: Annotated[
        PlaybookKey | None,
        Describe(
            "The id of the playbook whose change to adopt. Left out, every waiting change HQ can adopt is adopted."
        ),
    ] = None


def _everyone(_principal: Principal) -> bool:
    return True


def _decided(planned: AdoptionPlan, playbook: str | None) -> tuple[PlaybookChange, ...]:
    """The changes a decision on ``playbook`` takes, or every one that waits
    when it names none; a refusal for a playbook the scan neither holds
    nor removes, and a refusal for one a person rejected."""

    if playbook is None:
        return planned.changes
    chosen = tuple(change for change in planned.changes if change.key == playbook)
    if chosen:
        return chosen
    if playbook in planned.proposal.rejected_playbooks:
        raise PolicyError("That playbook's change was rejected.")
    if playbook not in planned.procedures and playbook not in planned.before:
        raise RecordNotFound("No playbook of this scan result has that id.")
    return ()


class Decided(NamedTuple):
    """A scan result, and the one playbook of it a decision is on, None for all of it."""

    proposal: SourceProposal
    playbook: str | None


def _named(named: Mapping[str, Any]) -> Decided | None:
    pk = str(named.get("proposal", ""))
    proposal = scan_result(int(pk)) if pk.isdecimal() else None
    return Decided(proposal, named.get("playbook") or None) if proposal is not None else None


SCAN = Addressed(find=_named, missing="No scan result has that ID.", by=("proposal",))


def _weighed(on: Decided) -> tuple[AdoptionPlan, tuple[PlaybookChange, ...], dict[str, AdoptedProcedure]]:
    """What adopting takes, the changes it chooses and the catalog it leaves, or HQ's refusal of it."""

    planned = plan(on.proposal.pk, on.playbook or "")
    chosen = tuple(change for change in _decided(planned, on.playbook) if not change.problems)
    catalog = dict(planned.before)
    for change in chosen:
        if change.procedure is None:
            catalog.pop(change.key, None)
        else:
            catalog[change.key] = change.procedure
    # A playbook adopted from another commit may hold the name a chosen one would.
    if alike := alike_ids({key: key for key in catalog}):
        raise PolicyError(REFUSED, details={"refused": [alike_words(key, other) for key, other in alike.items()]})
    return planned, chosen, catalog


ADOPTS = Need("change-adoptable", asks(_weighed), "HQ can't adopt it")


def _rejected(on: Decided) -> bool:
    return on.proposal.rejected_at is not None or on.playbook in on.proposal.rejected_playbooks


def _waits(on: Decided) -> None:
    if not _decided(judged(on.proposal.pk), on.playbook):
        raise PolicyError("This scan result has no change waiting to be adopted.")


# One rejected already is answered so, and asks nothing.
REJECTS = Need(
    "change-waits",
    asks(_waits),
    "This scan result has no change waiting to be adopted",
    applies=lambda on: not _rejected(on),
)


class Adoption(NamedTuple):
    """What the approval of a head adopts beside applying it: every change of
    the head's own scan that waits and HQ can adopt."""

    proposal: SourceProposal
    # The catalog it leaves, by playbook.
    catalog: Mapping[str, AdoptedProcedure]
    # What the approval binds of it. The digest is of every playbook as the scan leaves it, so a
    # rejection, or any other adoption that would leave another catalog, refuses it.
    bound: dict[str, Any]


def adopting(revision: str) -> Adoption | None:
    """What approving the head ``revision`` adopts, by its newest scan; None
    where that changes nothing HQ can adopt, was rejected, or was read before
    the scan adopted now, which adopting it would take back."""

    def read() -> Adoption | None:
        scan, now = SourceProposal.objects.filter(revision=revision).order_by("-pk").first(), adopted()
        if scan is None or scan.rejected_at is not None or (now is not None and (now.proposal_id or 0) > scan.pk):
            return None
        try:
            planned, chosen, catalog = _weighed(Decided(scan, None))
        except PolicyError:
            return None
        if not chosen:
            return None
        bound = {"proposal": str(scan.pk), "digest": _digest(catalog)}
        gains = _widens(planned.before, planned.procedures, {change.key for change in chosen}, files=False)
        page = f"https://github.com/{scan.repository}/commit/{revision}"
        varied = dict.fromkeys(_varied(planned.before, chosen), page)
        said = {"playbooks": [change.title for change in chosen], "widens": gains, "varied": varied}
        return Adoption(scan, catalog, bound | said)

    return read_once(f"automation.adopting:{revision}", read)


ADOPTION: Final = "Adopts"


def adopts_said(bound: Mapping[str, Any]) -> tuple[tuple[str, Answer], ...]:
    """What an approval adopts, as it binds that (``Adoption.bound``): how many
    playbooks change, over the variables files that alone move them, by the
    commit that shows their lines, or, in the tone that asks to be read, over
    what their runs may do that they could not before."""

    if not bound:
        return ()
    changes, widens, varied = len(bound["playbooks"]), bound["widens"], bound.get("varied") or {}
    if varied:
        short = f"{counted(len(varied), 'variables file', 'variables files')} for {counted(changes, 'playbook')}"
        return ((ADOPTION, Answer(short, each=tuple(declared_link(*file) for file in varied.items()))),)
    short = counted(changes, "playbook change", "playbook changes")
    lead = Phrase(short, Tone.ATTENTION) if widens else short
    return ((ADOPTION, Answer(lead, each=tuple(map(Quoted, widens)))),)


def may_adopt(acting: Principal) -> None:
    """Refuse an approval that adopts, unless the person who gives it may adopt."""

    permit(command_spec(ADOPT), consenter(acting))


def adopt_approved(run: OperationRequest, named: Mapping[str, Any], *, first: Callable[[], None]) -> str:
    """Adopt what the approval of ``run`` ``named``, as its approver, who may
    still, and do ``first`` before what the adoption itself has read again:
    the digest adopted. Refused where the scan it named would leave another
    catalog than it named."""

    acting = acting_for(run)
    person = held_now(consenter(acting))
    permit(command_spec(ADOPT), person)
    found = adopting(str(run.input["parameters"]["revision"]))
    if found is None or any(found.bound[each] != named[each] for each in ("proposal", "digest")):
        raise PolicyError("HQ's playbooks changed since this was approved, so it adopted none.")
    with own_operation(run, operation=ADOPT, principal=acting):
        return _adopt(Decided(found.proposal, None), principal=person, first=first)["digest"]


def adopt(_command: AdoptProposal, *, principal: Principal, current: Decided) -> Adopted:
    """Adopt the change the proposal makes to one playbook, or every change
    that waits and HQ can adopt, so each runs from the proposal's commit;
    every other playbook stays as it was adopted, and one HQ can't adopt
    still waits."""

    return _adopt(current, principal=principal, first=lambda: None)


@transaction.atomic
def _adopt(current: Decided, *, principal: Principal, first: Callable[[], None]) -> Adopted:
    """The one writer of a catalog: ``adopt``'s, or an approved head's
    (``adopt_approved``), whose own next step goes ``first``, once each
    record is as adopted."""

    planned, chosen, catalog = _weighed(current)
    held_now = adopted()
    if not chosen:
        return {
            "ok": True,
            "adopted": False,
            "digest": held_now.digest if held_now else "",
            "widened": [],
            "message": "Already adopted.",
        }
    proposal = planned.proposal
    row = AdoptedCatalog.objects.create(
        proposal=proposal,
        branch=proposal.branch,
        revision=proposal.revision,
        author=proposal.author,
        procedures=[catalog[key].model_dump(mode="json") for key in sorted(catalog)],
        digest=_digest(catalog),
    )
    derive_records(principal=principal)
    first()
    held = _read_again(chosen, row.digest, principal=principal)
    preview_heads()
    # Every caller's commands moved: this process builds its own anew once
    # the row commits, every other at its next request (``generation``), and
    # a stream is told.
    transaction.on_commit(catch_up, robust=True)
    agent_registry.tools_changed(_everyone)
    widened = _widens(planned.before, planned.procedures, (change.key for change in chosen))
    message = prose("Adopted.", *held)
    return {"ok": True, "adopted": True, "digest": row.digest, "widened": widened, "message": message}


def _read_again(chosen: Iterable[PlaybookChange], adopted_as: str, *, principal: Principal) -> list[str]:
    """Queue, as HQ's own work after ``principal``'s adoption, a run of each read ``chosen``
    changes that states a reading HQ runs it to take and ``principal`` may
    run, on every machine it reaches, once for the catalog ``adopted_as``:
    what the playbook read as adopted before stands only until the playbook
    as adopted now reads it. Why each that could not be queued was not."""

    registry = operation_registry()
    held = []
    for change in chosen:
        manifest = registry.get(change.key) if change.change == "changed" else None
        if manifest is None or not any(reads(manifest, kind) for kind in manifest.readings):
            continue
        # Nothing the adopter could not ask for themselves.
        if not principal.permits(run_authority(manifest.effect)):
            continue
        with hqs_own(READS):
            why = queue_read(
                manifest, principal=internal_principal("controller"), once=f"{READS}:{manifest.id}:{adopted_as}"
            )
        if why:
            held.append(why)
    return held


@transaction.atomic
def derive_records(*, principal: Principal) -> None:
    """Every adopted procedure's record as its manifest now pins it, and none
    for a procedure no longer adopted, written as HQ.

    The one writer of these records, run by each adoption and each sweep, so
    the records are the adopted catalog whatever wrote or removed one between.
    A dropped procedure's record goes, unless runs name it: those are history,
    so it stays as their anchor, retired (``ProviderSpec.sourced``) and listed
    nowhere.
    """

    # Read from the newest catalog, an adoption in this transaction included.
    catch_up()
    named = {resource_key(manifest.id): manifest for manifest in operation_registry().values()}
    held = {record.key: record for record in ManagedResource.objects.select_for_update().filter(key__in=named)}
    for key, manifest in named.items():
        current, spec = held.get(key), pinned(manifest)
        if current is None or current.kind != OPERATION_KIND or current.spec != spec:
            save_sourced(
                ManagedResourceCommand(
                    key=key, kind=OPERATION_KIND, spec=spec, enabled=current.enabled if current else True
                ),
                principal=principal,
                current=current,
            )
    for record in ManagedResource.objects.filter(kind=OPERATION_KIND, operations=None).exclude(key__in=named):
        say_on_delete(record, f"Stopped tracking {record.key}: no longer adopted")
        record.delete()


class Rejected(TypedDict):
    """What a rejection did: whether what it names waited to be decided until now."""

    ok: Literal[True]
    rejected: Annotated[bool, Describe("False when what it names was already rejected.")]
    message: CallMessage


@dataclass(frozen=True, slots=True)
class RejectProposal:
    """The scan result to reject, and the one playbook to reject from it."""

    proposal: Annotated[ScanResult, Field(title="Scan result")]
    playbook: Annotated[
        PlaybookKey | None,
        Describe(
            "The id of the playbook whose change to reject, which keeps it as adopted. "
            "Left out, the whole scan result is rejected."
        ),
    ] = None


@transaction.atomic
def reject(command: RejectProposal, *, principal: Principal, current: Decided) -> Rejected:
    """Set aside the change a scan result makes to one playbook, which stays
    as adopted, or the whole scan result, so nothing of it waits to be
    adopted until the next scan reads another commit."""

    proposal = SourceProposal.objects.select_for_update().get(pk=current.proposal.pk)
    if _rejected(Decided(proposal, current.playbook)):
        return {"ok": True, "rejected": False, "message": "Already rejected."}
    if command.playbook is not None:
        proposal.rejected_playbooks = [*proposal.rejected_playbooks, command.playbook]
        proposal.save(update_fields=("rejected_playbooks",))
    else:
        proposal.rejected_at = timezone.now()
        proposal.save(update_fields=("rejected_at",))
    preview_heads()
    return {"ok": True, "rejected": True, "message": "Rejected."}


def prune_proposals() -> int:
    """Delete proposals older than the routine audit window that nothing
    still needs: never the newest, the one adopted now, one a playbook was
    adopted from (``_bound_as``) or one a machine last released an app at,
    which says what changed since. Returns how many."""

    cutoff = timezone.now() - timedelta(days=int(settings.SEVERINO_AUDIT_ROUTINE_DAYS))
    newest = SourceProposal.objects.order_by("-pk").values_list("pk", flat=True).first()
    adopted = AdoptedCatalog.objects.values_list("proposal_id", flat=True).first()
    keep = [kept for kept in (newest, adopted) if kept is not None]
    stale = SourceProposal.objects.filter(created_at__lt=cutoff).exclude(pk__in=keep)
    stale = stale.exclude(revision__in={row.revision for row in operation_registry().values()})
    stale = stale.exclude(revision__in=set(pulls().released.values()))
    return delete_by_rows(stale)[SourceProposal._meta.label]


def capability_specs() -> tuple[CapabilitySpec, ...]:
    """The automation source's commands: Adopt and Reject, which decide on what a scan proposes."""

    return (
        CapabilitySpec(
            ADOPT,
            "Adopt one playbook's change from a scanned commit, or every waiting change HQ can adopt. "
            "HQ refuses a commit GitHub did not verify, or one that carries an ansible.cfg or a plugins "
            "directory. Only an operator adopts, never through an agent.",
            Effect.INFRASTRUCTURE_CHANGE,
            # Held only at the operator's own interfaces (security.HELD_ONLY_AT).
            Capability.ADOPT_PLAYBOOKS,
            AdoptProposal,
            adopt,
            addressed=SCAN,
            needs=(ADOPTS,),
            execution_notes=(
                "Every change at once leaves a playbook HQ can't run waiting.",
                "Compare it, playbook by playbook, with the adopted playbooks.",
                "Adopted playbooks run from this commit; the others stay as they were.",
                "A run of a changed playbook that waits for approval can no longer be approved.",
                "A changed read that states a reading runs again on its machines.",
            ),
            label="Adopt the playbooks",
            verb="Adopt",
            # The commit's author proposed the change.
            approves=True,
            variants=(("all", "Adopt all"), (ADOPTABLE, "Adopt all HQ can")),
            home=automation_sources.PLAYBOOKS,
            tools=("github_app",),
        ),
        CapabilitySpec(
            REJECT,
            "Reject one playbook's change from a scanned commit, which keeps that playbook as adopted, or the "
            "whole commit, which leaves nothing to adopt until a scan reads another commit. Only an operator "
            "rejects, never through an agent.",
            Effect.REMOTE_WRITE,
            Capability.ADOPT_PLAYBOOKS,
            RejectProposal,
            reject,
            addressed=SCAN,
            needs=(REJECTS,),
            execution_notes=("Mark the playbook's change or the scan result rejected, recorded under your name.",),
            label="Reject a scanned commit",
            verb="Reject",
            variants=(("all", "Reject all"),),
            home=automation_sources.PLAYBOOKS,
            tools=("github_app",),
        ),
    )
