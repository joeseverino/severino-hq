"""A playbook as HQ would run it, and each one a scan found judged for that:
what its sidecar declares, what Ansible says of it, and the files its adoption
binds.

How a commit is judged and what an adoption binds: docs/Architecture.md,
"Adopting the playbooks".
"""

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Self

from django.utils.text import get_text_list
from pydantic import BaseModel, StringConstraints, ValidationError, model_validator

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
from .contracts import pascal
from .quoted import Quoted
from .reasons import Reason, checked
lazy from .input_errors import problem
lazy from .ui import ended

if TYPE_CHECKING:
    from hq.domains.control_plane.playbook_models import SourceProposal

# Where a role's own files sit, beside a playbook or at the project's root.
ROLES = "roles"
# Where Ansible loads variables by itself, beside a playbook (its ``host_group_vars`` plugin).
VARIABLES = ("group_vars", "host_vars")


_CHANGE_CHECKED = Reason(
    "change_checked", "is a change, which needs preconditions and verification: its play's pre_tasks and post_tasks"
)
_HEAD_PREVIEWED = Reason(
    "head_previewed",
    "previews each new head, so it is a change written for named hosts whose one required input is its revision",
)


class AdoptedProcedure(ProcedureTerms):
    """One procedure of an adopted catalog: what its sidecar declares, what
    Ansible says of it, the commit it runs at, the files it runs, and the ones
    of that commit no playbook runs that it reads (``_read_beyond``), each by
    its object id."""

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


def _role_files(playbook: str, roles: Iterable[str], paths: Iterable[str]) -> set[str]:
    """The files of the roles a playbook lists, wherever Ansible finds them."""

    places = [f"{ROLES}/{role}/" for role in roles]
    beside = PurePosixPath(playbook).parent
    if str(beside) != ".":
        places += [f"{beside}/{ROLES}/{role}/" for role in roles]
    return {path for path in paths if any(path.startswith(place) for place in places)}


def _read_beyond(
    terms: ProcedureTerms, playbook: str, shared: Mapping[str, str], pulled: dict[str, str]
) -> dict[str, str]:
    """The files adopting ``playbook`` binds beyond its own: each its plays
    pull in (``pulled``), and of ``shared``, the ones no playbook runs, those
    its paths take, or, where they say which heads it is previewed at
    (``previews_head``), the variables Ansible loads beside it."""

    beside = PurePosixPath(playbook).parent
    loaded = tuple(f"{beside / each}/" for each in VARIABLES)
    return pulled | {
        path: name
        for path, name in shared.items()
        if (path.startswith(loaded) if terms.previews_head else selects(terms.paths, path))
    }


@dataclass(frozen=True, slots=True)
class Unadoptable:
    """A playbook of a scan HQ can't adopt: the key and title its row is
    compared by, and every problem it has."""

    key: str
    title: str
    problems: tuple[str, ...]


def judged_procedures(
    proposal: SourceProposal, undeclared: Callable[[Any], list[str]]
) -> tuple[dict[str, AdoptedProcedure], dict[str, Unadoptable]]:
    """Each playbook of the scan HQ could adopt, by its id, and each one it
    can't, by its sidecar: HQ's judgment as it is now, of what the worker
    reported then, ``undeclared`` saying what a sidecar names that HQ has none of."""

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
    alike = alike_ids(declared)
    # An approval of a head takes the whole scan, so one playbook brings the head to its machines.
    previewing = [
        scanned["sidecar"]
        for scanned in proposal.procedures
        if isinstance(said := scanned["declaration"], dict) and said.get("previews_head") is True
    ]
    found: dict[str, AdoptedProcedure] = {}
    unadoptable: dict[str, Unadoptable] = {}
    for scanned in proposal.procedures:
        name = scanned["sidecar"]
        problems = [alike_words(declared[name], alike[name])] if name in alike else []
        problems += [*scanned["problems"], *undeclared(scanned["declaration"])]
        if name in previewing and len(previewing) > 1:
            sets = get_text_list(previewing, "and")
            problems.append(f"HQ previews one playbook at each head, and {sets} set previews_head. Import them in one.")
        procedure = _procedure(proposal, scanned, objects, used[name], shared, problems)
        if procedure is not None:
            found[procedure.id] = procedure
            continue
        unadoptable[name] = Unadoptable(
            declared.get(name, name),
            Quoted(scanned["title"] or name),
            tuple(map(Quoted, problems)),
        )
    return found, unadoptable


def alike_ids(ids: Mapping[str, str]) -> dict[str, str]:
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


def alike_words(key: str, other: str) -> str:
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
    keeps it from that: those of ``problems``, and each one its terms have,
    added to them."""

    said = scanned["declaration"]
    pulled = {path: objects[path] for path in scanned["pulled_in"] if path in objects and path not in used}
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
            shared=_read_beyond(declaration, scanned["playbook"], shared, pulled),
        )
    except ValidationError as exc:
        for where, why in map(problem, exc.errors()):
            problems.append(ended(f"Its {where} {why}" if where else f"It {why}"))
        return None
    return None if problems else procedure
