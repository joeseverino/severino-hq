"""The default hold: which changes wait for a person before any operator rule.

One rule under the capability runner's hold and the consent every
declaration write asks (``capabilities.Consented.admits``), so the two cannot
disagree, and read by the provider contract and the policy page to say it.
"""

from typing import Any

from hq.domains.control_plane.models import ManagedResource
lazy from hq.domains.control_plane.providers import PROVIDERS

from .approval_subjects import DECLARATIONS
from .security import Principal, is_agent
lazy from .infrastructure import declared_resources


def may_be_held_by_default(spec) -> bool:
    """The capability-level half of held_by_default, for describing a default without a target."""

    return spec.effect.changes and bool(spec.writes or spec.subject_resource == DECLARATIONS)


def held_by_default(spec, command: Any, target: Any, *, principal: Principal) -> bool:
    """The default before any operator rule: a call that writes a gated
    declaration waits, by every kind it touches: those its command writes, the
    kind of the record it names, and the kind it makes or turns that into. A
    press, with no ``command`` yet, is asked of every row a page draws, so its
    record is found in the one read of them."""

    if not may_be_held_by_default(spec):
        return False
    kinds = {*spec.writes, getattr(command, "kind", "")}
    if target is not None and spec.subject_resource == DECLARATIONS:
        if command is None:
            kinds.update(each.kind for each in declared_resources() if each.key == str(target))
        else:
            kinds.update(ManagedResource.objects.filter(key=str(target)).values_list("kind", flat=True))
    return any(kind in PROVIDERS and kind_waits(PROVIDERS[kind], principal, spec) for kind in kinds)


def needs_approval(provider, spec=None) -> bool:
    """Whether an agent's change to this kind waits for a person, asked by ``spec`` when it is known.

    The unit is the resource kind, never the capability effect: an effect says
    how forceful an act is, not how much stands behind what it acts on, and
    gating it would put every container restart in front of a person. A kind
    waits when it stands behind access to the estate (``requires_approval``)
    or the public internet sees it (``public_effect``).
    """

    if provider.requires_approval:
        return True
    # Adopting makes HQ's copy equal what is live, so nothing public moves.
    return provider.public_effect and (spec is None or not spec.copies_live)


def kind_waits(provider, principal: Principal, spec=None) -> bool:
    """The one rule under the hold and the consent a declaration write asks.

    A kind that stands behind access waits for anybody without a person
    behind them. One the public sees waits for an agent, as its delete does,
    so an operator's own change, from the host's shell or their device, runs.
    """

    if not needs_approval(provider, spec):
        return False
    return provider.requires_approval or is_agent(principal.interface)
