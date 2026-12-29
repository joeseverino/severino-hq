"""When a condition began to hold.

A resource's conditions are replaced by every report, so on their own they say
what holds now and never since when. Drift is the case that needs it: "changed
outside HQ" is only half an answer without the moment it was first seen, which
is what lets a finding name what happened near then.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict, get_args

from django.utils import timezone
from pydantic import Field

from hq.platform.application.json_schemas import MESSAGE

from .moments import moment

Kind = Literal["Ready", "Drifted", "Degraded"]
READY, DRIFTED, DEGRADED = get_args(Kind)
type ConditionType = Annotated[
    Kind,
    Field(
        description="What a condition says of a resource: it is as declared, it differs from the declaration, or it "
        "needs attention.",
        json_schema_extra={"x-enum-varnames": ["ConditionReady", "ConditionDrifted", "ConditionDegraded"]},
    ),
]
# What says something is wrong with a resource, whatever its own state.
PROBLEMS = (DRIFTED, DEGRADED)
# The reason of a ``Degraded`` a reading raises where what differs is the
# thing's own report (``ProviderSpec.reported_fields``).
REPORTED = "Reported"


def holding(conditions: Iterable[Any] | None, *types: Kind) -> list[dict[str, Any]]:
    """The conditions that hold now, of ``types`` when any are named."""

    return [
        item
        for item in conditions or ()
        if isinstance(item, dict) and item.get("status") is True and (not types or item.get("type") in types)
    ]


def problem_in(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """What work that ended found wrong, from its ``result``: None where it
    left all in place, and only then is it said to be done."""

    return next(iter(holding(result.get("conditions"), *PROBLEMS)), None)


def stamped(
    previous: Iterable[Any], conditions: Iterable[Mapping[str, Any]], now: datetime | None = None
) -> list[dict[str, Any]]:
    """``conditions``, each carrying ``since``: kept from the previous report
    while the same condition holds the same way, else now."""

    earlier = {
        (item.get("type"), item.get("status")): item.get("since")
        for item in previous or ()
        if isinstance(item, Mapping) and item.get("since")
    }
    stamp = (now or timezone.now()).isoformat()
    return [
        {**item, "since": earlier.get((item.get("type"), item.get("status"))) or item.get("since") or stamp}
        for item in conditions
    ]


def held_since(conditions: Iterable[Any], condition_type: Kind) -> datetime | None:
    """When the named condition began to hold, or None when it does not."""

    found = holding(conditions, condition_type)
    return moment(found[0].get("since")) if found else None


@MESSAGE
class Condition(TypedDict):
    type: ConditionType
    status: bool
    reason: str
    message: str
