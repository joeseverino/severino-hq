"""A stand-in for what an event told HQ: one stored as the bridge stores an
event whose declaration gives it a fact, its body one of the declaration's
own with what a test says over it."""

from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.provider_adapters import INBOUND


def told(
    subject: str,
    event: str,
    about: str,
    says: dict[str, Any] | None = None,
    *,
    at: datetime | None = None,
    asking: bool = False,
    provider: str = GITHUB,
) -> None:
    """``provider``'s ``event`` of ``subject``, about ``about``, told at
    ``at`` (now): its fact's example body, or its asking one, as the Worker
    forwards it, less the example's own instants, with ``says`` over it."""

    spec = INBOUND[provider]
    fact = spec.facts[spec.declared(event)]
    example = fact.read(fact.asking if asking else fact.example)["fact"]
    said = {name: value for name, value in example.items() if not name.endswith("_at")}
    stamp = at or timezone.now()
    InboundEvent.objects.create(
        provider=provider,
        event=event,
        subject=subject,
        # Named by what it says, so an estate built twice names it the same.
        delivery_id=str(uuid5(NAMESPACE_URL, f"{provider}/{subject}/{event}/{about}/{says}")),
        source=InboundSource.WORKER,
        received_at=stamp,
        outcome=InboundOutcome.APPLIED,
    ).told(about=about, said_at=stamp, fact={**said, **(says or {})}).save()
