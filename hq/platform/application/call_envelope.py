"""What a capability call carries beside its command, read once for every door.

Read once the caller's authority is settled, so a bad target or stale-write
token is refused in one sentence wherever it was sent, and a caller without the
grant learns nothing of either.
"""

import re
from collections.abc import Mapping
from typing import Annotated, Any, NotRequired, TypedDict, Unpack, cast

from pydantic import (
    ConfigDict,
    Field,
    Strict,
    StrictStr,
    TypeAdapter,
    ValidationInfo,
    WithJsonSchema,
    with_config,
)

from .command_fields import Checked, Reason, RequiredText
from .command_target import INTEGER_TARGET, TARGET_KINDS
from .describe import Describe
from .integration_specs import CapabilitySpec
from .json_schemas import json_schema
from .moments import moment
from .reasons import declared_only
from .record_errors import HostRefusal, Refused
from .records.fields import RecordId
from .refusal_codes import Code


def _as_its_kind(value: str | int, info: ValidationInfo) -> str | int:
    """``value``, refused where it is text its capability's target kind has a pattern for and does not match."""

    kind = TARGET_KINDS.get((info.context or {}).get("target_kind") or "")
    if kind is None or not kind.pattern or not isinstance(value, str) or re.fullmatch(kind.pattern, value):
        return value
    raise (_NOT_AN_ID if kind.pattern == INTEGER_TARGET else _NOT_ITS_FORM).refused()


_NOT_AN_ID = Reason("target_id", "must be the id of the record it acts on")
_NOT_ITS_FORM = Reason("target_form", "must be in the expected format")


def _whole(value: Any) -> Any:
    """``value`` as an integer where it is a JSON number with nothing after its point, which JSON Schema's
    ``integer`` admits (``2.0``); anything else unchanged, for the strict integer to judge."""

    return int(value) if isinstance(value, float) and value.is_integer() else value


def _moment(value: str) -> str:
    """``value`` unchanged once it reads as a date and time: it is compared with the record's ``updated_at`` as written."""

    if moment(value, zero_is_never=False) is None:
        raise ValueError
    return value


# The stale-write token every capability call may carry, one definition in
# every request schema.
type ExpectedUpdatedAt = Annotated[
    StrictStr,
    Checked(_moment, Reason("expected_updated_at", "must be a date and time, as the record's updated_at says it")),
    # The whole schema: inside an alias, this replaces what a Field beside it would say.
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
            "description": (
                "The target's `updated_at`, copied as it was last read. Where the command checks it, a record "
                "changed since is refused `conflict`; without it the record is taken as it is now."
            ),
            "examples": ["2026-11-02T14:30:00.123456+00:00"],
        }
    ),
]


def _named_instance(value: str) -> str:
    """``value`` unchanged once it reads as ``<workflow>:<key>``."""

    if not re.fullmatch(_INSTANCE, value):
        raise ValueError
    return value


_INSTANCE = r"[^:]+:.+"


# The workflow instance a call is the press of, as ``sequences`` names one:
# what a page's link carries as ``?flow=``, and an instance's read its ``instance``.
type InstanceName = Annotated[
    StrictStr,
    Checked(_named_instance, Reason("instance", "must be `<workflow>:<key>`, as a workflow names its instance")),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": f"^{_INSTANCE}$",
            "description": (
                "The workflow instance this call is the press of, `<workflow>:<key>`, as the `sequences` read "
                "names it in `instance` and its `press.call` carries. A press its instance does not offer now is "
                "refused `precondition`, and a workflow HQ has none of `not_found`; without it the call is filed "
                "under the one instance that offers it."
            ),
        }
    ),
]


# The workflow instance a held request or a run was filed in, as an answer names it.
type FiledIn = Annotated[
    str | None,
    Describe(
        "The workflow instance it was filed in, `<workflow>:<key>`, which the `sequences` read reads by while "
        "its subject stands; null for none."
    ),
]


@with_config(ConfigDict(extra="forbid"))
class CallEnvelope(TypedDict):
    """A capability call: the command, the record it acts on, that record as it was last read, and the
    workflow instance it is the press of."""

    payload: NotRequired[
        Annotated[dict[str, Any], Field(description="The command: the fields its input schema names.")]
    ]
    target: NotRequired[
        Annotated[
            Annotated[RecordId, Strict(), Checked(_whole, mode="before")] | Annotated[RequiredText, Strict()],
            Checked(_as_its_kind),
            Field(description="The record the command acts on, by its identifier."),
        ]
    ]
    expected_updated_at: NotRequired[ExpectedUpdatedAt]
    instance: NotRequired[InstanceName]


ENVELOPE = TypeAdapter(CallEnvelope)
declared_only(ENVELOPE.core_schema, "A call")
ENVELOPE_SCHEMA: Mapping[str, Any] = json_schema(ENVELOPE)


class Beside(TypedDict, total=False):
    """What HQ's own code names beside a call's payload, None naming nothing."""

    target: str | int | None
    expected_updated_at: str | None
    instance: str | None


if (beside_payload := CallEnvelope.__annotations__.keys() - {"payload"}) != Beside.__annotations__.keys():
    raise TypeError(f"Beside names each field of CallEnvelope but its payload: {', '.join(sorted(beside_payload))}.")


def called(payload: Mapping[str, Any], **beside: Unpack[Beside]) -> CallEnvelope:
    """The call HQ's own code makes of ``payload`` and what it names beside it."""

    return cast(CallEnvelope, {"payload": payload} | {name: said for name, said in beside.items() if said is not None})


def read_call(spec: CapabilitySpec, sent: Mapping[str, Any]) -> CallEnvelope:
    """``sent`` as a call of ``spec``, refused by what it carries.

    Whether a target belongs is the capability's alone, so it is asked here
    rather than of the envelope, whose schema every capability shares.
    """

    if spec.target and sent.get("target") is None:
        said, code = "requires a target: send the record it acts on as target.", Code.TARGET_REQUIRED
    elif not spec.target and "target" in sent:
        said, code = "does not accept a target: send the call without one.", Code.TARGET_NOT_ALLOWED
    else:
        return ENVELOPE.validate_python(sent, context={"target_kind": spec.target and spec.target.sent_as})
    raise HostRefusal(Refused(f"{spec.name} {said}", code=code, details={"field": "target"}))
