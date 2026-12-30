"""What a held request is about, and how a handler declares the baseline a
person compares it to and the words its card reads.

The declarations alone, apart from ``approvals``, which measures a request and
decides it, so a handler, a policy and a card read them without loading the
gate.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, NamedTuple

from django.utils.crypto import salted_hmac

from hq.platform.core.digests import canonical

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource

    from .record_errors import Refused
    from .sequence_steps import Flow

DECLARATIONS = "records"


def fingerprint(capability: str, target: Any, payload: dict[str, Any], baseline: dict[str, Any]) -> str:
    """One digest over the requested call and the state it was read against.

    Both halves matter and for different reasons. The call is what would run, so
    a second request differing by one character is a different decision. The
    baseline is what a person compared it to, so a declaration that moves while
    the request waits makes the comparison they were shown untrue, and an
    approval of an untrue comparison is not an approval of anything.

    Keyed, since the caller is answered with it: the baseline may hold what
    the caller may not read, which a plain digest would let it guess and check.
    """

    covered = canonical(
        {
            "capability": capability,
            "target": "" if target is None else str(target),
            "payload": payload,
            "baseline": baseline,
        }
    )
    return salted_hmac("approval-request", covered, algorithm="sha256").hexdigest()


# The key of a measured baseline that holds the comparison a person decides
# on, as ``{"before": ..., "after": ..., "label": ...}``, with the ``kind`` whose
# schema words them where they are a kind's settings (``approval_review.preview``).
COMPARED = "compared"
# The key of a measured baseline that holds what the change reaches that a
# person should weigh before approving it, each a sentence the card warns with
# (``approval_review.review``).
WARNINGS = "warnings"


class ToRun(NamedTuple):
    """A warning that ends in a command to run where HQ cannot, drawn to copy."""

    said: str
    command: str

    def __str__(self) -> str:
        return f"{self.said} {self.command}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Declaration:
    """One declaration a change writes, and the record it writes over, None
    for a new one or where the write finds it by what it says."""

    spec: Mapping[str, Any]
    kind: str = ""
    key: str = ""
    enabled: bool = True
    was: ManagedResource | None = None
    # Whether the change removes it.
    gone: bool = False
    # Whether it stands only while the action the command asks runs (``ProviderSpec.ends_with``).
    anchors: bool = False

    @property
    def already(self) -> bool:
        """Whether the record it writes over says this now."""

        was = self.was
        return was is not None and (was.key, was.kind, was.spec, was.enabled) == (
            self.key,
            self.kind,
            self.spec,
            self.enabled,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Change:
    """What a call would write, worked out before it is held or runs: what a
    held request is measured against, what its card compares, and whether
    anything would change at all are each read off it."""

    # The thing it changes, by its kind and key.
    kind: str
    key: str
    # What it moves, as it stands and as it would, where the one declaration
    # it writes does not say it, what heads the comparison, and the kind whose
    # schema words them.
    before: Mapping[str, Any] | None = None
    after: Mapping[str, Any] | None = None
    label: str = "Will change"
    worded_by: str = ""
    # What it reaches that a person should weigh, a sentence each.
    warnings: tuple[str | ToRun, ...] = ()
    # What else it was worked out from: moved, a held request is stale.
    read: Mapping[str, Any] = frozendict()
    declares: tuple[Declaration, ...] = ()
    # Whether it is worth asking for where nothing it compares moves: work
    # done over again (an apply, a run).
    again: bool = False
    # The workflow instance it is a step of whoever asks for it and however,
    # None where its press alone says (``instances.filed_for``).
    flow: Flow | None = None

    @property
    def already(self) -> bool:
        """Whether everything stands as it would leave it."""

        if self.again:
            return False
        if self.before is not None:
            return self.before == self.after
        return bool(self.declares) and all(each.already for each in self.declares)

    @property
    def baseline(self) -> dict[str, Any]:
        """What a request held for it is measured against and drawn from."""

        baseline = dict(self.read)
        before, after, kind = self.before, self.after, self.worded_by
        if before is None and len(self.declares) == 1:
            (each,) = self.declares
            before, after = each.was.spec if each.was else {}, each.spec
            kind = kind or each.kind
        if before is not None:
            worded = {"kind": kind} if kind else {}
            baseline[COMPARED] = {"before": before, "after": after, "label": self.label, **worded}
        if self.warnings:
            baseline[WARNINGS] = list(self.warnings)
        return baseline


@dataclass(frozen=True, slots=True)
class Declares:
    """``CapabilitySpec.change`` for a command that writes declarations of one
    ``kind``, worked out from its record alone (``of``): the kind decides who
    waits for a person, and ``resource_operations.declare`` writes them."""

    kind: str
    of: Callable[[Any], Change | Refused]

    def __call__(self, _command: Any, current: Any) -> Change | Refused:
        change = self.of(current)
        if not isinstance(change, Change):
            return change
        return replace(change, declares=tuple(replace(each, kind=self.kind) for each in change.declares))


def every_call(_command: Any) -> bool:
    """``CapabilitySpec.waits`` for a command whose every call from an agent waits."""

    return True


# What each such command says of itself, for an agent to read before it asks.
WAITS_FOR_APPROVAL = "Agents need approval for this."


def no_rule_allows(spec) -> bool:
    """Whether every call of ``spec`` an agent asks waits for a person, so no agent rule may allow it."""

    return spec.waits is every_call
