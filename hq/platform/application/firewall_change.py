"""One path of a machine's firewall added, changed or removed in the list its repository keeps.

The controller judges the path, commits its lines alone and merges them
(``controller/providers/firewall_change.go``). The machine takes it from git by
the playbook that sets it up, which HQ previews at that commit and, where the
preview says this change and no other, applies (``firewall_setup``)."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain, count
from typing import Annotated, Final, Literal, cast

from django.db import transaction
from pydantic import Field

from hq.domains.control_plane.models import ApprovalRequest, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.firewall import (
    INTERNET,
    NAME,
    NAME_KEPT,
    REASON_KEPT,
    REASON_SENT,
    TAILNET,
    FirewallEntry,
    FirewallList,
    FirewallName,
    FirewallPath,
)
from hq.domains.control_plane.provider_adapters.github import FIREWALL_PATH_KIND, SaveAsked

from .action_links import Press
from .approval_subjects import Change, Declaration, every_call
from .command_fields import Describe
from .effects import Effect
from .integration_specs import ADD, CapabilitySpec
from .labels import capfirst
from .reasons import Checked
from .record_errors import HostRefusal, PolicyError, RecordNotFound
from .records.commands import EDIT
from .references import Kind
from .resource_operations import ACTION_CAPABILITY, OperationAsked, declare_one, request_step
from .security import Capability
from .sequences import HeldBack, one_at_a_time
lazy from .approval_review import ChangePreview, compared_with
lazy from .capabilities import Consented, consent
lazy from .entity_links import entity_link
lazy from .infrastructure import save_carried
lazy from .instance_rows import Carried, Move, Place, named_by
lazy from .landings import Landing
lazy from .locate import machines_index
lazy from .machine_ports import list_held
lazy from .run_cancel import CancelRunCommand, cancel_run
lazy from .sequence_steps import Flow
lazy from .tables import Fact
lazy from .ui import ended

# The workflow each is a step of (``firewall_flow``), by its name.
WORKFLOW: Final = "firewall"
SET: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.SAVE]
REMOVE: Final = "firewall.path.remove"
# What a save hands its apply: the list it changes, by the name git gives its content.
SAW: Final = "saw"
# And the save it took back before anything applied that, by its id.
TAKES_BACK: Final = "takes_back"
# The modes of the two that say another word for them.
UNDO = "undo"


def _sentence(sent: str) -> str:
    """A reason as the list holds it, its full stop added. Its first letter stays
    as written, since it may open on an app's or a machine's name."""

    return ended(re.sub(r"[\s!?]+$", "", sent))


type ListedName = Annotated[str, Field(pattern=NAME, max_length=NAME_KEPT)]
type Server = Annotated[
    str, Field(max_length=100, title="Machine"), Describe(api="The machine whose firewall it is, by its name in HQ.")
]


@dataclass(frozen=True, slots=True)
class RemovePathCommand:
    """One path a machine's firewall is to let through no more."""

    server: Server
    name: Annotated[ListedName, Field(title="Path"), Describe(api="What the machine's list calls it.")]


@dataclass(frozen=True, slots=True)
class SetPathCommand:
    """One path of a machine's firewall, as its list is to say it."""

    server: Server
    source: Annotated[
        ListedName, Field(title="From"), Describe(api="Who may open it, by the name the machine's list gives it.")
    ]
    target: Annotated[
        ListedName, Field(title="To"), Describe(api="What is opened, by the name the machine's list gives it.")
    ]
    reason: Annotated[
        str,
        Field(
            title="Reason",
            pattern=REASON_SENT,
            max_length=REASON_KEPT,
            examples=["People read their notes there."],
        ),
        Checked(_sentence),
        Describe(api="The reason it is open, in one line. HQ adds its full stop."),
    ]
    ports: Annotated[
        tuple[Annotated[int, Field(ge=1, le=65535)], ...],
        Field(title="Port", max_length=32),
        Describe(
            api="Each port it opens. Empty for its target's own, and for a way out from the tailnet to the internet, which opens any."
        ),
    ] = ()
    protocols: Annotated[
        tuple[Literal["tcp", "udp"], ...],
        Field(title="Protocol", max_length=2),
        Describe(api="What it opens them over. Empty for TCP."),
    ] = ()
    name: Annotated[
        str,
        Field(title="Path", pattern=rf"^(?:{NAME[1:-1]})?$", max_length=NAME_KEPT),
        Describe(
            api="What the machine's list calls it, for good. One it lists is changed, and any other is added by that "
            "name. Empty adds one HQ names by its two ends."
        ),
    ] = ""


def through(source: str, target: str) -> bool:
    """Whether a path is a device's way out to the internet through the machine, the one that opens any port."""

    return (source, target) == (TAILNET, INTERNET)


@dataclass(frozen=True, slots=True)
class PathChange:
    """A call worked out: the list, and its path as it stands and as it would, None where it holds none."""

    machine: str
    repository: str
    held: FirewallList
    was: FirewallEntry | None
    now: FirewallEntry | None
    # The save it takes back before anything applied that; None for a change of its own.
    undoes: HeldBack | None = None

    @property
    def name(self) -> str:
        return next(each["name"] for each in (self.now, self.was) if each is not None)

    @property
    def spec(self) -> dict[str, str]:
        return {"repository": self.repository, "server": self.held["server"], "name": self.name}

    @property
    def flow(self) -> Flow:
        before, after = said(self.held, self.was), said(self.held, self.now)
        moves = tuple(
            Move(what=each, before=before.get(each, ""), after=after[each], field=True)
            for each in after
            if before.get(each) != after[each]
        )
        does = "Add" if self.was is None else "Remove" if self.now is None else "Change"
        on = entity_link("machine", self.machine)
        carries = Carried(
            names={**self.spec, "machine": self.machine, "does": does},
            moves=moves,
            on=(Place(name=on.label, url=on.url),),
        )
        file = list_file(self.held["server"])
        saw = next((each["object"] for each in self.held["files"] if each["path"] == file), "")
        at = key_of(self.machine, self.name)
        if self.undoes is not None:
            # A step of the change it takes back, which stays what that instance is of.
            return Flow(WORKFLOW, at, hands={SAW: saw, TAKES_BACK: str(self.undoes.work.pk)})
        return Flow(WORKFLOW, at, carries, hands={SAW: saw})


def _own(held: FirewallList, name: str) -> list[int]:
    return next((each["ports"] for each in held.get("names", ()) if each["name"] == name), [])


def said(held: FirewallList, entry: FirewallEntry | None) -> dict[str, str]:
    """``entry`` of ``held`` in a reader's words, a port it leaves to its target as that target's own; {} for none."""

    if entry is None:
        return {}
    names = {each["name"]: each["said"] for each in held.get("names", ())}
    source, target = entry["source"], entry["target"]
    ports = entry["ports"] or ([] if through(source, target) else _own(held, target))
    return {
        "From": capfirst(names[source]) if names.get(source) else source,
        "To": capfirst(names[target]) if names.get(target) else target,
        "Port": ", ".join(map(str, ports)) or "Any",
        "Protocol": " and ".join(each.upper() for each in entry["protocols"]) or "Any",
        "Reason": entry["reason"],
    }


def asked(held: FirewallList, entry: FirewallEntry) -> dict[str, str]:
    """``entry`` as the form that changes it holds it: no port where it opens its target's own."""

    ports = [] if entry["ports"] == _own(held, entry["target"]) else entry["ports"]
    return {
        "source": entry["source"],
        "target": entry["target"],
        "ports": ", ".join(map(str, ports)),
        "protocols": " ".join(entry["protocols"]) or "tcp",
        "reason": entry["reason"],
    }


def _left(server: str, was: FirewallEntry | None, now: FirewallEntry | None) -> tuple[FirewallList, bool] | None:
    """The machine's list, and whether it holds the path a save left as ``now`` says; None where HQ cannot read it."""

    entry = was or now
    try:
        _machine, _repository, held = the_list(server)
    except HostRefusal:
        return None
    if entry is None:
        return None
    stands = next((seen(each) for each in held["paths"] if each["name"] == entry["name"]), None)
    return held, said(held, stands) == said(held, now)


def undoing(server: str, was: FirewallEntry | None, now: FirewallEntry | None) -> Press | None:
    """The press that leaves the path as it ``was``, while git holds it as ``now`` says; None once it does not."""

    left, entry = _left(server, was, now), was or now
    if left is None or entry is None or not left[1]:
        return None
    at = {"server": server, "name": entry["name"]}
    return Press(REMOVE, at, variant=UNDO) if was is None else Press(SET, at, asked(left[0], was), variant=UNDO)


def undone(server: str, was: FirewallEntry | None, now: FirewallEntry | None) -> bool:
    """Whether git holds the path otherwise than a save left it, as ``now`` says; a list HQ cannot read says no."""

    left = _left(server, was, now)
    return left is not None and not left[1]


def landing(work: OperationRequest) -> Landing:
    """What a save says in git: each field it changes, as the path's page says it, and the path's reason."""

    asked = cast(SaveAsked, work.input)
    was, now = asked["was"], asked["now"]
    left = _left(named_by(work).get("machine", ""), was, now)
    # The names alone, where HQ can read the list no more.
    held = left[0] if left is not None else cast(FirewallList, {})
    before, after = said(held, was), said(held, now)
    moves = tuple(
        Move(what=each, before=before.get(each, ""), after=after.get(each, ""))
        for each in after or before
        if before.get(each) != after.get(each)
    )
    entry = now or was
    return Landing(moves, entry["reason"] if entry is not None else "")


def key_of(machine: str, name: str) -> str:
    return f"{machine}/{name}"


def list_file(server: str) -> str:
    """A machine's list in its repository."""

    return f"firewall/{server}/paths.yml"


def seen(path: FirewallPath) -> FirewallEntry:
    """``path`` as HQ read it, each port it opens said."""

    return FirewallEntry(
        name=path["name"],
        source=path["source"]["name"],
        target=path["target"]["name"],
        ports=path["ports"],
        protocols=path["protocols"],
        reason=path["reason"],
    )


def the_list(server: str) -> tuple[str, str, FirewallList]:
    """The machine called ``server``, the repository that holds its list, and that list, refused where it has none HQ can read."""

    machine = machines_index().named(server)
    found = list_held(machine)
    if found is None:
        raise RecordNotFound("No repository HQ reads holds a list of that machine's firewall.")
    repository, held = found
    if held["fault"]:
        raise PolicyError("Its list in git cannot be read, so it is mended there.", details={"file": [held["fault"]]})
    return machine, repository, held


def path_of(held: FirewallList, name: str) -> FirewallPath:
    """Its path called ``name``, refused where it has none, or where HQ needs it."""

    path = next((each for each in held["paths"] if each["name"] == name), None)
    if path is None:
        listed = {"names": [each["name"] for each in held["paths"] if not each["fixed"]]}
        raise RecordNotFound("That machine's list has no path of that name. Name one of those listed.", details=listed)
    if path["fixed"]:
        raise PolicyError("HQ needs that path, so it stays as it is.")
    return path


def _offered(held: FirewallList, name: str, *, leads: Literal["asks", "opens"]) -> FirewallName:
    offered = {each["name"]: each for each in held.get("names", ()) if each[leads]}
    if name not in offered:
        listed = {"names": [*offered]}
        if leads == "asks":
            raise RecordNotFound("No path leads from that name. Name one of those listed.", details=listed)
        raise RecordNotFound("No path leads to that name. Name one of those listed.", details=listed)
    return offered[name]


def _named(held: FirewallList, source: str, target: str) -> str:
    """A name for a new path, by its two ends and set apart from those listed."""

    taken = {each["name"] for each in held["paths"]}
    for last in chain([""], (f"-{number}" for number in count(2))):
        name = f"{source}-{target}"[: NAME_KEPT - len(last)].rstrip("-") + last
        if name not in taken:
            return name
    raise AssertionError("Counting ends at no name.")


def planned(command: SetPathCommand | RemovePathCommand) -> PathChange:
    """What ``command`` would write, or why it cannot be written."""

    machine, repository, held = the_list(command.server)
    now = None if isinstance(command, RemovePathCommand) else _entry(command, held)
    name = now["name"] if now is not None else command.name
    # One of no name listed is added, by the name it was given.
    listed = now is None or any(each["name"] == name for each in held["paths"])
    was = seen(path_of(held, name)) if listed else None

    def reverses(work: OperationRequest) -> bool:
        asked = work.input or {}
        left, before = said(held, asked.get("now")), said(held, asked.get("was"))
        return (left, before) == (said(held, was), said(held, now))

    undoes = one_at_a_time(WORKFLOW, key_of(machine, name), reverses=reverses)
    return PathChange(machine, repository, held, was, now, undoes)


def _entry(command: SetPathCommand, held: FirewallList) -> FirewallEntry:
    _offered(held, command.source, leads="asks")
    target = _offered(held, command.target, leads="opens")
    ports, protocols = sorted({*command.ports}), list[str](sorted({*command.protocols}))
    if through(command.source, command.target):
        if ports or protocols not in ([], ["tcp"]):
            raise PolicyError("A way out from the tailnet to the internet opens any port, so name none.")
        protocols = []
    elif not ports and not target["ports"]:
        raise PolicyError("That name has no port of its own, so name each port the path opens.")
    else:
        protocols = protocols or ["tcp"]
    return FirewallEntry(
        name=command.name or _named(held, command.source, command.target),
        source=command.source,
        target=command.target,
        ports=ports,
        protocols=protocols,
        reason=command.reason,
    )


def changing(command: SetPathCommand | RemovePathCommand) -> Change:
    change = planned(command)
    record = ManagedResource(kind=FIREWALL_PATH_KIND, spec=change.spec)
    return Change(
        kind=Kind.MACHINE,
        key=change.machine,
        before=said(change.held, change.was),
        after=said(change.held, change.now),
        label=f"{change.repository} · {list_file(change.held['server'])}",
        declares=(Declaration(spec=change.spec, kind=FIREWALL_PATH_KIND, was=record, anchors=True),),
        # The path and the machine its approval is titled by.
        read={"name": change.name, "hosts": [change.machine]},
        flow=change.flow,
    )


def _change(command: SetPathCommand | RemovePathCommand | None, named: object) -> Change | None:
    """What ``command`` changes. A press not made yet says it of the path it
    names, so one HQ needs is refused as its removal is drawn."""

    if command is None:
        given = cast(Mapping[str, str], named)
        if not (given.get("server") and given.get("name")):
            return None
        command = RemovePathCommand(given["server"], given["name"])
    return changing(command)


@transaction.atomic
def save_path(command: SetPathCommand | RemovePathCommand, *, consented: Consented) -> OperationAsked:
    """Have the controller merge the list as ``command`` leaves it."""

    change = planned(command)
    if change.undoes is not None and (queued := change.undoes.queued) is not None:
        # Refused once a worker has it.
        cancel_run(CancelRunCommand(str(queued.pk)), principal=consent(consented).principal, current=queued)
    save = partial(save_carried, principal=consent(consented).principal)
    record, _ = declare_one(FIREWALL_PATH_KIND, change.spec, save)
    carries = SaveAsked(was=change.was, now=change.now)
    return request_step(
        record, OperationRequest.Action.SAVE, consented=consented, flow=change.flow, carries={**carries}
    )


# What each command goes on to once git holds its change.
_GOES_ON: Final = (
    "Commit that alone, open a pull request and merge it at once.",
    "Preview the machine's setup at that commit.",
    "Apply it where an operator pressed or approved the change and the preview says that change and no other.",
    "Leave any other preview for an operator to apply.",
)


def _shown(held: ApprovalRequest) -> ChangePreview:
    """What it changes, and that approving it is all it asks of a person."""

    applies = Fact("On approval", "Saved to git, then applied if the preview shows only this change")
    shown = compared_with(held)
    # One added is said by its values, since each of them is new.
    leads = () if shown.compares else shown.rows
    return replace(shown, facts=(applies,), beside="applied if the preview shows only this", leads=leads)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            SET,
            "Add a path to a machine's firewall, or change one, in the list its repository keeps.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            SetPathCommand,
            save_path,
            change=lambda command, _named: changing(command) if command is not None else None,
            waits=every_call,
            shown=_shown,
            subject_resource="machines",
            label="Change a firewall path",
            verb=EDIT,
            variants=((ADD, "Add a path"), (UNDO, "Undo")),
            wants="change a firewall path",
            execution_notes=(
                "Change the path's own lines in the machine's list, or write them after its last like it.",
                *_GOES_ON,
            ),
            tools=("github_app",),
        ),
        CapabilitySpec(
            REMOVE,
            "Take a path out of a machine's firewall, in the list its repository keeps.",
            Effect.DESTRUCTIVE,
            Capability.MANAGE_INFRASTRUCTURE,
            RemovePathCommand,
            save_path,
            change=_change,
            waits=every_call,
            shown=_shown,
            subject_resource="machines",
            label="Remove a firewall path",
            verb="Remove",
            variants=((UNDO, "Undo"),),
            wants="remove a firewall path",
            execution_notes=(
                "Take the path's own lines out of the machine's list, with the comments above them.",
                *_GOES_ON,
            ),
            tools=("github_app",),
        ),
    )
