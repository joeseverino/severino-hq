"""What can be done about a finding: a command HQ runs, one a person runs by
hand and why, or what to do in words; and how an answer writes them.

Apart from ``findings.model`` so a record an answer carries can name these
without loading every detector.
"""

import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import Field

lazy from hq.domains.control_plane.observations.host import UNIT_KIND

from ..action_links import READ_NOW_CAPABILITY, ActionLink
from ..command_fields import Describe
from ..display_words import QUOTED, display
from ..effects import Effect
from ..json_schemas import Written
from ..non_empty import RequiredText, holds_something
lazy from ..capabilities import capability_spec, capability_words
lazy from ..command_routes import command_reach
lazy from ..infrastructure import enabled_resources

if TYPE_CHECKING:
    from ..topology_model import TopologyNode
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
    NO_PLAYBOOK = "No playbook HQ has adopted does it on this machine."


@dataclass(frozen=True, slots=True)
class Press:
    """A command HQ runs through its own route, offered only to a reader who may run it.

    Derivation writes it, from a detector's ``Does``: a detector names the
    command, and never the link a reader presses."""

    link: ActionLink
    kind: Annotated[Literal["press"], Describe("A command HQ runs, pressed through `link`.")] = "press"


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


@dataclass(frozen=True, slots=True)
class Does:
    """A registered command HQ runs about a finding, offered as a press to a
    reader who may run it and as ``by_hand`` to one who may not.

    It names no command line, so nothing HQ can do is handed out to paste.
    ``intent`` is its words for the press where the command's would not say
    it; ``at`` is the link to the page that offers a press for each of its
    finding's parts (a check), which a finding whose presses repeat their
    words part by part offers in their place; ``url`` and ``method`` name a
    route that runs it on something other than its target. Whether it is
    offered now is its command's to say (``refused_when``)."""

    capability: str
    # A command about one record names it; any other the fields its route takes.
    target: str | Mapping[str, str] = ""
    by_hand: ByHand | None = None
    intent: str = ""
    at: ActionLink | None = None
    variant: str = ""
    url: str = ""
    method: str = "GET"

    def __post_init__(self) -> None:
        # The one place a fix names a command, so the one place it is held to
        # being one HQ has and one a press may run.
        spec = capability_spec(self.capability)
        if spec is None:
            raise ValueError(f"{self.capability!r} is not a command HQ has.")
        if isinstance(self.target, Mapping):
            # A fix is a key of the findings it folds, so what it names is frozen.
            object.__setattr__(self, "target", frozendict(self.target))
        if spec.effect == Effect.DESTRUCTIVE:
            raise ValueError(f"{self.capability!r} is destructive, and a finding never offers it as a press.")
        if self.capability == READ_NOW_CAPABILITY and (self.target or self.variant or self.url or self.intent):
            raise ValueError("Reading again reads what its finding rests on (`read_again`), and names nothing else.")

    @property
    def label(self) -> str:
        return self.intent or capability_words(self.capability, self.variant)

    @property
    def effect(self) -> str:
        """What running it does, as its command declares."""

        spec = capability_spec(self.capability)
        return spec.effect if spec else ""

    @property
    def reach(self) -> tuple[str, str]:
        """Where it is pressed, and how: its own route, else where its command is reached."""

        if self.url:
            return self.url, self.method
        url, answers_get = command_reach(self.capability, self.target, self.variant)
        return url, "GET" if answers_get else "POST"


def read_again() -> Does:
    """Read again what a finding rests on: derivation presses it with the
    finding's own ``read_now``, one post its row answers in place."""

    return Does(READ_NOW_CAPABILITY)


@display
class Do:
    """What to do, in words, where no exact command can be named, with the
    value it has the reader set or copy, drawn as code since words cannot hold it."""

    text: Annotated[RequiredText, Describe("What to do, in a sentence or two.")]
    notes: StepNotes = ()
    value: Annotated[str, Describe("What it has the reader set or paste, exactly; empty when it has none.")] = field(
        default="", metadata=QUOTED
    )
    label: Annotated[
        RequiredText, Describe("Its words on the control that opens it on a closed row, short as a button's.")
    ] = field(kw_only=True)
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
    given: pressed for a reader who may run it, drawn refused where its record
    will not take it now. ``otherwise`` is what is done where no press would
    run now (one refused, a reader not granted it, a target "" names none),
    and the only reason beside it. Its command is held to one a press may run
    where its press is built, as a ``Does``."""

    capability: str
    target_of: Callable[[Finding, TopologyNode | None], str] | None = None
    intent: str = ""
    variant: str = ""
    otherwise: Outside | Yours | None = None

    def __post_init__(self) -> None:
        pickled_by_name(self.target_of)

    def target(self, finding: Finding, node: TopologyNode | None) -> str:
        return self.target_of(finding, node) if self.target_of else (node.label if node else "")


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
    page: Callable[[Finding, TopologyNode | None], ActionLink]

    def __post_init__(self) -> None:
        holds_something(self)


@display
class Yours:
    """A finding its operator settles by judgment HQ cannot make for them:
    what to decide, and why it is theirs."""

    step: Do
    why: RequiredText

    def __post_init__(self) -> None:
        holds_something(self)


# How a finding is settled, the one place its reason is said: a remedy HQ
# runs has nowhere to put a sentence that HQ cannot.
type Remedy = Runs | Plays | Outside | Yours


# What can be done about a finding: HQ does it, or a person does it by hand,
# and the two never overlap, since a ``Does`` holds no command line.
type Fix = Does | ByHand

# What a detector says to do about its finding, in order.
type Advice = Fix | Do

# One step of a finding's help as a reader is shown it: each says which it is
# by its kind, and holds only what that kind has.
type Step = Annotated[
    Press | ByHand | Do,
    Field(discriminator="kind"),
    Describe("One step of what to do about a finding, told apart by its `kind`."),
]


def told(label: str, command: str, why: Why, notes: tuple[str, ...] = ()) -> ByHand | Do:
    """``command`` to run by hand where one could be written for it, else ``label`` in words."""

    return ByHand(label, command, why, notes=notes) if command else Do(label, notes, label=label)


# A finding's steps and its check as every answer that carries them says them.
WrittenStep = Annotated[dict[str, Any], Written(Step)]
type WrittenSteps = Annotated[
    list[WrittenStep],
    Describe(
        "What to do about it, in order: a command HQ runs (`press`), a command you run on your own machine "
        "with why it is yours (`run`), or what to do in words (`do`)."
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
    """``capability`` on the declaration of HQ's own ``unit``, shown to a
    reader who may not press it as the systemctl command of its verb, or
    ``command``: on ``machine`` over ssh, or where they are for None; that
    command alone for a unit HQ does not declare. Both say the command's
    words, or ``intent``'s where those tell it apart from another unit's on
    the same item, so no unit's own title is ever a control's label."""

    label = intent or capability_words(capability)
    line = command or f"systemctl {capability.rpartition('.')[2].replace('_', '-')} {shlex.quote(unit)}"
    # A verb HQ holds is the reader's to run by hand only where they are not granted it.
    by_hand = (
        (ByHand(label, f"sudo {line}", Why.NOT_GRANTED, notes=notes),)
        if machine is None
        else ByHand.on(machine, label, line, Why.NOT_GRANTED, notes)
    )
    if not (key := unit_key(unit)):
        return by_hand
    return (Does(capability, key, by_hand=by_hand[0] if by_hand else None, intent=intent),)
