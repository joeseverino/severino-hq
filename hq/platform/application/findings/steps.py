"""What can be done about a finding: a command HQ runs, one a person runs by
hand and why, or what to do in words; and how an answer writes them.

Apart from ``findings.model`` so a record an answer carries can name these
without loading every detector.
"""

import re
import shlex
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

lazy from hq.domains.control_plane.observations.host import UNIT_KIND

from ..action_links import READ_NOW_CAPABILITY, ActionLink, Press
from ..command_fields import Describe
from ..display_words import QUOTED, display
from ..json_schemas import Written
from ..non_empty import RequiredText, holds_something
lazy from ..capabilities import capability_words
lazy from ..infrastructure import enabled_resources

if TYPE_CHECKING:
    from ..topology_model import TopologyRecord
    from .model import Finding

type StepNotes = Annotated[tuple[str, ...], Describe("What to know before or after it, a sentence each.")]


class Why(StrEnum):
    """Why a command is a person's to run rather than HQ's: the closed set of
    reasons, each said as the sentence a reader is shown."""

    SUDO = "It asks for a sudo password HQ does not hold."
    TOUCH_ID = "It asks for Touch ID, which only you can give."
    LOGIN = "It asks for a sign-in only you can make."
    OTHER_MACHINE = "It runs on a machine HQ has no way to reach."
    FIRST_INSTALL = "HQ is not set up there yet, so nothing of HQ's can run it."
    CHANNEL = "It restores the way HQ reaches the machine, so HQ cannot do it through that way."
    NOT_GRANTED = "HQ is not granted this."
    NO_COMMAND = "HQ has no command that does this."
    NO_PLAYBOOK = "No playbook HQ has adopted does it on this machine."


@dataclass(frozen=True, slots=True)
class OfferedPress:
    """A command HQ runs, as the reader it is offered to presses it."""

    link: ActionLink
    # The press it was offered from, for a door that writes it as a call of its own; None for a page's.
    press: Press | None = None
    # How a list of steps draws it, beside the command and the words that say theirs (``Step``).
    kind: Literal["press"] = "press"


# A machine name a shell takes as one word.
_MACHINE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@display
class ByHand:
    """A command a person runs on their own machine, and why HQ does not."""

    label: Annotated[str, Describe("What running it does, said before the command.")]
    command: Annotated[str, Describe("The exact command to paste into a shell on the machine it names.")] = field(
        metadata=QUOTED
    )
    why: Why
    machine: Annotated[str, Describe("The machine it acts on over ssh; empty for one run where you are.")] = ""
    notes: StepNotes = ()
    kind: Annotated[Literal["run"], Describe("A command you run.")] = "run"

    def __post_init__(self) -> None:
        if not self.command.strip():
            raise ValueError("A ByHand names its command; a step said in words is a Do.")

    @classmethod
    def on(cls, machine: str, label: str, command: str, why: Why, notes: tuple[str, ...] = ()) -> tuple[ByHand, ...]:
        """``command`` as root on ``machine``, pasted over ssh, or nothing where
        the name is not one a shell takes as one word, so no step carries a
        command built on a guess. The command never says sudo itself: this adds it."""

        if command.startswith("sudo "):
            raise ValueError("A command on a machine is run as root by ByHand.on; it does not say sudo.")
        if not _MACHINE_NAME.match(machine or "") or not command.strip():
            return ()
        escaped = re.sub(r'(["\\$`])', r"\\\1", command.strip())
        return (cls(label, f'ssh {machine} "sudo {escaped}"', why, machine, notes),)


@display
class Do:
    """What to do, in words, where no exact command can be named, with the
    value it has the reader set or copy, drawn as code since words cannot hold it."""

    text: Annotated[RequiredText, Describe("What to do, in a sentence or two.")]
    _: KW_ONLY
    notes: StepNotes = ()
    value: Annotated[str, Describe("What it has the reader set or paste, exactly; empty when it has none.")] = field(
        default="", metadata=QUOTED
    )
    label: Annotated[
        RequiredText, Describe("Its words on the control that opens it on a closed row, short as a button's.")
    ]
    kind: Annotated[Literal["do"], Describe("An instruction in words.")] = "do"

    def __post_init__(self) -> None:
        holds_something(self)


def pickled_by_name(reads: Callable | None) -> None:
    """Refuse a reader a derived finding cannot carry: the finding is kept
    pickled, and pickle stores a function by the name its module holds it at,
    which a lambda or a nested function has none of."""

    if reads is not None and "<" in getattr(reads, "__qualname__", "<"):
        raise TypeError(f"{reads!r} is read off a kept finding, so it is a function its module names.")


@display
class Runs:
    """A finding HQ settles by running ``capability`` on what ``target_of``
    reads off the finding and the node it is about, that node where none is
    given: its rule's ``Press``, read off the finding. ``otherwise`` is what is
    done where that press would not run now (``capabilities.refusal``, or a target
    "" names none), and the only reason beside it."""

    capability: str
    _: KW_ONLY
    target_of: Callable[[Finding, TopologyRecord | None], str] | None = None
    intent: str = ""
    variant: str = ""
    otherwise: Outside | Yours | None = None

    def __post_init__(self) -> None:
        pickled_by_name(self.target_of)

    def press(self, finding: Finding, node: TopologyRecord | None) -> Press | None:
        """The press that settles ``finding``; None where nothing it names is its command's to run on."""

        # Reading again names no record: derivation says what the finding rests on.
        again = self.capability == READ_NOW_CAPABILITY
        target = ""
        if self.target_of:
            target = self.target_of(finding, node)
        elif node and not again:
            target = node.key or node.label
        return Press(self.capability, target, intent=self.intent, variant=self.variant) if again or target else None


@display
class Plays:
    """A finding the adopted playbook that lists its rule among those it
    ``fixes`` settles, one run over every machine a group of them names;
    drawn refused, as ``Why.NO_PLAYBOOK``, while none adopted does it on a
    machine HQ runs playbooks on (``playbook_reach.logged_in``), and left to
    ``step`` on any other.
    ``step`` is what that refused press says; an adopted playbook's press
    says its playbook's title."""

    step: Do


@display
class Outside:
    """A finding settled outside HQ: what to do, why HQ cannot, and ``page``,
    where it is done, read off the finding and its subject and drawn as the
    finding's primary link."""

    step: Do
    why: RequiredText
    page: Callable[[Finding, TopologyRecord | None], ActionLink | None]

    def __post_init__(self) -> None:
        holds_something(self)
        pickled_by_name(self.page)


@display
class Yours:
    """A finding its operator settles by judgment HQ cannot make for them:
    what to decide, and why it is theirs."""

    step: Do
    why: RequiredText
    _: KW_ONLY

    def __post_init__(self) -> None:
        holds_something(self)


# How a finding is settled, the one place its reason is said: a remedy HQ
# runs has nowhere to put a sentence that HQ cannot.
type Remedy = Runs | Plays | Outside | Yours


# What can be done about a finding: HQ does it, or a person does it by hand,
# and the two never overlap, since a ``Press`` holds no command line.
type Fix = Press | ByHand

# What a detector says to do about its finding, in order.
type Advice = Fix | Do

# One step of a finding's help as a reader is shown it.
type Step = OfferedPress | ByHand | Do
# One a person takes, told apart by its kind.
type PersonStep = Annotated[
    ByHand | Do,
    Field(discriminator="kind"),
    Describe("One step you take about a finding, told apart by its `kind`."),
]


def told(label: str, command: str, why: Why, notes: tuple[str, ...] = ()) -> ByHand | Do:
    """``command`` to run by hand where one could be written for it, else ``label`` in words."""

    return ByHand(label, command, why, notes=notes) if command else Do(label, notes=notes, label=label)


type WrittenSteps = Annotated[
    list[Annotated[dict[str, Any], Written(PersonStep)]],
    Describe(
        "What you do about it, in order: a command to run on your own machine with why it is yours "
        "(`run`), or what to do in words (`do`)."
    ),
]
type WrittenReason = Annotated[
    str, Describe("Why HQ can neither run a fix nor name an exact command for it; empty when it can do either.")
]


def unit_key(unit: str) -> str:
    """The key of the declaration of HQ's own ``unit``, or "" for one HQ does not declare."""

    return next((r.key for r in enabled_resources() if r.kind == UNIT_KIND and r.spec.get("unit") == unit), "")


def on_unit(
    capability: str,
    unit: str,
    machine: str | None,
    *,
    command: str = "",
    notes: tuple[str, ...] = (),
    intent: str = "",
) -> tuple[Fix, ...]:
    """``capability`` on the declaration of HQ's own ``unit``, or, for a unit
    HQ does not declare, the systemctl command of its verb, or ``command``:
    on ``machine`` over ssh, or where they are for None. Both say the
    command's words, or ``intent``'s where those tell it apart from another
    unit's on the same item, so no unit's own title is ever a control's label."""

    if key := unit_key(unit):
        return (Press(capability, key, intent=intent),)
    label = intent or capability_words(capability)
    line = command or f"systemctl {capability.rpartition('.')[2].replace('_', '-')} {shlex.quote(unit)}"
    if machine is None:
        return (ByHand(label, f"sudo {line}", Why.NOT_GRANTED, notes=notes),)
    return ByHand.on(machine, label, line, Why.NOT_GRANTED, notes)
