"""How a preview was turned down: by a request to apply it that was rejected,
which also turns down every preview of the head it ran at."""

from dataclasses import dataclass, replace
from functools import cached_property

from django.db.models import Q

from hq.domains.control_plane.models import ApprovalRequest, ApprovalState, OperationRequest

from .asks import decided
from .automation_runs import APPLY
from .labels import dotted
from .projection import read_once
from .quoted import Quoted
from .security import INTERNAL_INTERFACE
from .sequences import Read
lazy from .automation_heads import HEAD
lazy from .doors import NOBODY, Attribution
lazy from .history import asking, who_did_each
lazy from .instances import flow_of
lazy from .work_runs import run_url


@dataclass(frozen=True)
class Rejection:
    """How a preview was turned down: the request to apply it that a person or an agent rejected."""

    request: ApprovalRequest

    @property
    def told(self) -> bool:
        return self.request.requested_interface == INTERNAL_INTERFACE

    @cached_property
    def by(self) -> Attribution:
        (who,) = who_did_each(asking(ApprovalRequest, (self.request,), changed="state"))
        return who.get(str(self.request.pk), NOBODY)

    @property
    def note(self) -> str:
        """Why, as everyone is told it: the note on an agent's own request is that agent's alone to read."""

        return Quoted(self.request.decision_note if self.told else "")

    @property
    def why(self) -> str:
        """Who and why, on one line."""

        return str(dotted(Quoted(self.by.named), self.note))

    @property
    def read(self) -> Read:
        # Its request is told only to who may read it, so its preview's page stands for it.
        shown = run_url(str(self.request.payload["operation_id"]))
        stood = replace(decided(self.request), by=self.by.one_who_asked, note=self.note, url=shown)
        return Read(stood, approval=str(self.request.pk))


def rejection(preview: OperationRequest) -> Rejection | None:
    """How what ``preview`` would apply was turned down, None where nobody
    did: by a request to apply it, or, for one that ran at a head, any preview
    of that head, which stays turned down until a newer one is previewed."""

    if preview.resource is None:
        return None
    of = Q(payload__operation_id=str(preview.pk))
    if (flow := flow_of(preview)) is not None and flow.sequence == HEAD.name:
        of |= Q(instance__workflow=flow.sequence, instance__key=flow.key)
    asked = ApprovalRequest.objects.filter(of, resource_key=preview.resource.key, capability=APPLY)
    rejected = asked.filter(state=ApprovalState.REJECTED)
    found = read_once(f"head_rejection:{preview.pk}", lambda: tuple(map(Rejection, rejected)))
    # HQ's own ask says why to everyone.
    return min(found, key=lambda each: not each.told, default=None)
