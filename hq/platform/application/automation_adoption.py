"""Adopting a proposal: one scanned commit of the automation source becomes the
catalog HQ runs procedures from, once an operator agrees.

How a commit is judged, what is refused and how an adoption reaches every
process: docs/Architecture.md, "Adopting the playbooks". Adoption is a person's
act: ``adopt_playbooks`` is held only at the operator's own interfaces
(``security.HELD_ONLY_AT``), so an agent's adoption is refused, never held.
"""

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from pathlib import PurePosixPath
from typing import Annotated, Any, Final, Literal, NamedTuple, Self, TypedDict

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from pydantic import (
    BaseModel,
    Field,
    Strict,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal
from hq.platform.core.digests import digest
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.platform.core.audit import say_on_delete

from . import automation_sources
from .answer_fields import CallMessage
from .automation_inputs import AdoptedInput, ProcedureDeclaration, input_type, procedure_inputs
from .automation_manifest import (
    AUTHORED,
    PLAYBOOK,
    PLAYBOOK_LONGEST,
    REVISION,
    REVISION_INPUT,
    InputName,
    ProcedureTerms,
    Statement,
    selects,
)
from .checks import Need, asks
from .command_fields import Describe, RequiredText
from .command_target import Addressed
from .contracts import Effect, pascal
from .integration_specs import CapabilitySpec
from .projection import projected, projection_scope, read_once
from .quoted import Quoted
from .reasons import Reason, checked
from .record_errors import PolicyError, RecordNotFound
from .records.fields import RecordId
from .security import Capability, Principal
lazy from . import agent_registry
lazy from .approval_review import SUMMARY
lazy from .automation_runs import (
    READS,
    pinned,
    queue_read,
    reads,
    resource_key,
    run_authority,
)
lazy from .findings.rules import rule_for
lazy from .infrastructure import ManagedResourceCommand, save_sourced
lazy from .input_errors import problem
lazy from .labels import dotted, lower_first, prose, short_commit
lazy from .payload_words import field_words
lazy from .playbook_about import access_words, terms
lazy from .playbook_reach import reachable
lazy from .run_evidence import wording
lazy from .ui import ended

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
# Where a role's own files sit, beside a playbook or at the project's root.
ROLES = "roles"

# The most characters of an object id a comparison shows: enough to tell two apart.
SHOWN_OBJECT = 12


_CHANGE_CHECKED = Reason(
    "change_checked", "is a change, which needs preconditions and verification: its play's pre_tasks and post_tasks"
)
_HEAD_PREVIEWED = Reason(
    "head_previewed",
    "previews each new head, so it is a change written for named hosts whose one required input is its revision",
)


class AdoptedProcedure(ProcedureTerms):
    """One procedure of an adopted catalog: what its sidecar declares, what
    Ansible says of it, the commit it runs at, and the files it runs and the
    ones of that commit no playbook runs that its paths take (``shared``),
    each by its object id."""

    playbook: Annotated[str, StringConstraints(pattern=PLAYBOOK, max_length=PLAYBOOK_LONGEST)]
    title: Annotated[str, StringConstraints(max_length=200), AUTHORED]
    # The names of the play's own assertions before and after its work. A
    # read may state none; a change states each.
    preconditions: tuple[Statement, ...]
    verification: tuple[Statement, ...]
    inputs: dict[InputName, AdoptedInput]
    revision: Annotated[str, StringConstraints(pattern=REVISION)]
    files: dict[str, str]
    shared: dict[str, str]

    @model_validator(mode="after")
    @checked
    def _a_change_says_how_it_is_checked(self) -> Self:
        if self.effect.changes and not (self.preconditions and self.verification):
            raise _CHANGE_CHECKED.refused()
        required = {name for name, each in self.inputs.items() if each.required}
        if self.previews_head and not (self.effect.changes and self.hosts and required == {REVISION_INPUT}):
            raise _HEAD_PREVIEWED.refused()
        return self

    @cached_property
    def input_type(self) -> type[BaseModel]:
        """The closed model a run's parameters are validated with."""

        return input_type(self.id, self.inputs)

    def same(self, other: AdoptedProcedure) -> bool:
        """Whether ``other`` runs what this does: the commit apart, every
        term and every file the same."""

        return self.model_dump(exclude={"revision"}) == other.model_dump(exclude={"revision"})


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


def _role_files(playbook: str, roles: Iterable[str], paths: Iterable[str]) -> set[str]:
    """The files of the roles a playbook lists, wherever Ansible finds them."""

    places = [f"{ROLES}/{role}/" for role in roles]
    beside = PurePosixPath(playbook).parent
    if str(beside) != ".":
        places += [f"{beside}/{ROLES}/{role}/" for role in roles]
    return {path for path in paths if any(path.startswith(place) for place in places)}


@dataclass(frozen=True, slots=True)
class _Unadoptable:
    """A playbook of a scan HQ can't adopt: the key and title its row is
    compared by, and every problem it has."""

    key: str
    title: str
    problems: tuple[str, ...]


def _procedures(proposal: SourceProposal) -> tuple[dict[str, AdoptedProcedure], dict[str, _Unadoptable]]:
    """Each playbook of the scan HQ could adopt, by its id, and each one it
    can't, by its sidecar: HQ's judgment as it is now, of what the worker
    reported then."""

    objects = {entry["path"]: entry["object"] for entry in proposal.files}
    used = {scanned["sidecar"]: _used(scanned, objects) for scanned in proposal.procedures}
    # The files no playbook of the commit runs, which any of them may read.
    every = {path for paths in used.values() for path in paths}
    shared = {path: name for path, name in sorted(objects.items()) if path not in every}
    declared = {
        scanned["sidecar"]: said["id"]
        for scanned in proposal.procedures
        if isinstance(said := scanned["declaration"], dict) and isinstance(said.get("id"), str)
    }
    alike = _alike(declared)
    found: dict[str, AdoptedProcedure] = {}
    unadoptable: dict[str, _Unadoptable] = {}
    for scanned in proposal.procedures:
        name = scanned["sidecar"]
        problems = [_alike_words(declared[name], alike[name])] if name in alike else []
        procedure = _procedure(proposal, scanned, objects, used[name], shared, problems)
        if procedure is not None:
            found[procedure.id] = procedure
            continue
        unadoptable[name] = _Unadoptable(
            declared.get(name, name),
            Quoted(scanned["title"] or name),
            tuple(map(Quoted, problems)),
        )
    return found, unadoptable


def _alike(ids: Mapping[str, str]) -> dict[str, str]:
    """Each key of ``ids`` whose id another holds, or is named as one in the
    API (its types', its operation's), by that other id: ``pascal`` runs an
    id's words together, so ``unit_history`` and ``unit.history`` are one name."""

    first: dict[str, str] = {}
    alike: dict[str, str] = {}
    for key, each in sorted(ids.items(), key=lambda held: held[1]):
        if (holder := first.setdefault(pascal(each), key)) != key:
            alike[key] = ids[holder]
            alike.setdefault(holder, each)
    return alike


def _alike_words(key: str, other: str) -> str:
    if key == other:
        return f"Another sidecar names the id {key} too."
    return f"Its id {key} is named {pascal(key)} in HQ's API, as {other} is; rename one of them."


def _used(scanned: Mapping[str, Any], objects: Mapping[str, str]) -> set[str]:
    """The files a scanned playbook runs: its sidecar, the playbook, and its roles' files."""

    roles = [role["role"] for role in scanned["roles"]]
    return {scanned["sidecar"], scanned["playbook"], *_role_files(scanned["playbook"], roles, objects)}


def _procedure(
    proposal: SourceProposal,
    scanned: Mapping[str, Any],
    objects: Mapping[str, str],
    used: set[str],
    shared: Mapping[str, str],
    problems: list[str],
) -> AdoptedProcedure | None:
    """The playbook ``scanned`` as HQ would adopt it, None where any problem
    keeps it from that: the worker's own and each one HQ finds, added to
    ``problems``."""

    said = scanned["declaration"]
    problems += [*scanned["problems"], *_undeclared(said)]
    if said is None and problems:
        return None
    try:
        # As JSON, which the sidecar was read into: a list is a strict tuple there.
        declaration = ProcedureDeclaration.model_validate_json(json.dumps(said))
        # What the worker could not read says nothing of the rest of its playbook.
        if scanned["problems"]:
            return None
        inputs = procedure_inputs(scanned, declaration.inputs, problems)
        procedure = AdoptedProcedure(
            **declaration.model_dump(include=set(ProcedureTerms.model_fields)),
            playbook=scanned["playbook"],
            title=scanned["title"],
            preconditions=tuple(scanned["preconditions"]),
            verification=tuple(scanned["verification"]),
            inputs=inputs,
            revision=proposal.revision,
            files={path: objects[path] for path in sorted(used) if path in objects},
            shared={path: name for path, name in shared.items() if selects(declaration.paths, path)},
        )
    except ValidationError as exc:
        for where, why in map(problem, exc.errors()):
            problems.append(ended(f"Its {where} {why}" if where else f"It {why}"))
        return None
    return None if problems else procedure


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
        gained.append(f"HQ previews {named} by itself at each new head of its branch.")
    # A read's files too: a read held only by its declaration could be made to
    # read anything its login can by a change no person looked at.
    if after.files != before.files:
        gained.append(f"{named} runs different files.")
    if before.shared != after.shared:
        gained.append(f"{named} can read changed files beyond its playbook and roles.")
    return gained


def _widens(
    before: Mapping[str, AdoptedProcedure], after: Mapping[str, AdoptedProcedure], keys: Iterable[str]
) -> list[str]:
    """Each way adopting the playbooks ``keys`` names, as ``after`` holds
    them, over ``before`` lets a run do more."""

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
    return widens


def _summary(procedure: AdoptedProcedure) -> str:
    """Its Effect, Runs on and Access, in the Playbooks table's words."""

    said = terms(procedure)
    return str(dotted(said["effect"], ", ".join(reachable(procedure)), said["access"]))


def _shown(procedure: AdoptedProcedure, named: str) -> dict[str, Any]:
    """A playbook as you compare it: ``named``, the name its group is headed
    by, and what it is at a glance, then each term in the words its command's
    page uses, each file by the start of its object id. Its playbook is among
    its files, so it is not said again."""

    return {
        SUMMARY: {"label": named, "value": _summary(procedure)},
        "runs_on": list(reachable(procedure)),
        **terms(procedure),
        "inputs": [field_words(name) for name in procedure.inputs],
        "files": {path: name[:SHOWN_OBJECT] for path, name in procedure.files.items()},
        "shared_files": {path: name[:SHOWN_OBJECT] for path, name in procedure.shared.items()},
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


def _digest(procedures: Iterable[AdoptedProcedure]) -> str:
    return digest({"procedures": [procedure.model_dump(mode="json") for procedure in procedures]})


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
    _found, unadoptable = _procedures(proposal)
    return (
        *_carried(proposal),
        *(Quoted(f"{sidecar}: {problem}") for sidecar, found in unadoptable.items() for problem in found.problems),
    )


def _changes(
    before: Mapping[str, AdoptedProcedure],
    after: Mapping[str, AdoptedProcedure],
    unadoptable: Mapping[str, tuple[str, _Unadoptable]],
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
    procedures, unadoptable = _procedures(proposal)
    current = adopted()
    before = dict(operation_registry(current.digest)) if current else {}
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
    shown_before = {key: _shown(row, called_before[key]) for key, row in before.items() if key not in rejected}
    shown_after = {key: _shown(row, called_after[key]) for key, row in procedures.items() if key not in rejected}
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
    if alike := _alike({key: key for key in catalog}):
        raise PolicyError(REFUSED, details={"refused": [_alike_words(key, other) for key, other in alike.items()]})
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


@transaction.atomic
def adopt(_command: AdoptProposal, *, principal: Principal, current: Decided) -> Adopted:
    """Adopt the change the proposal makes to one playbook, or every change
    that waits and HQ can adopt, so each runs from the proposal's commit;
    every other playbook stays as it was adopted, and one HQ can't adopt
    still waits."""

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
    ordered = [catalog[key] for key in sorted(catalog)]
    proposal = planned.proposal
    row = AdoptedCatalog.objects.create(
        proposal=proposal,
        branch=proposal.branch,
        revision=proposal.revision,
        author=proposal.author,
        procedures=[procedure.model_dump(mode="json") for procedure in ordered],
        digest=_digest(ordered),
    )
    derive_records(principal=principal)
    held = _read_again(chosen, row.digest, principal=principal)
    automation_sources.preview_decided(proposal)
    # Every caller's commands moved: this process builds its own anew once
    # the row commits, every other at its next request (``generation``), and
    # a stream is told.
    transaction.on_commit(catch_up, robust=True)
    agent_registry.tools_changed(_everyone)
    widened = _widens(planned.before, planned.procedures, (change.key for change in chosen))
    message = prose("Adopted.", *held)
    return {"ok": True, "adopted": True, "digest": row.digest, "widened": widened, "message": message}


def _read_again(chosen: Iterable[PlaybookChange], adopted_as: str, *, principal: Principal) -> list[str]:
    """Queue, as ``principal``'s adoption, a run of each read ``chosen``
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
        if why := queue_read(manifest, principal=principal, once=f"{READS}:{manifest.id}:{adopted_as}"):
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
        say_on_delete(record, f"Forgot {record.key}: no longer adopted")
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
    automation_sources.preview_decided(proposal)
    return {"ok": True, "rejected": True, "message": "Rejected."}


def prune_proposals() -> int:
    """Delete proposals older than the routine audit window that nothing
    still needs: never the newest or the one adopted now. Returns how many."""

    cutoff = timezone.now() - timedelta(days=int(settings.SEVERINO_AUDIT_ROUTINE_DAYS))
    newest = SourceProposal.objects.order_by("-pk").values_list("pk", flat=True).first()
    adopted = AdoptedCatalog.objects.values_list("proposal_id", flat=True).first()
    keep = [kept for kept in (newest, adopted) if kept is not None]
    stale = SourceProposal.objects.filter(created_at__lt=cutoff).exclude(pk__in=keep)
    deleted = 0
    for proposal in stale.iterator():
        with transaction.atomic():
            proposal.delete()
        deleted += 1
    return deleted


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
