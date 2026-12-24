"""The one refusal contract: the envelope every code (``refusal_codes.Code``) is answered in, and how a
failure becomes one.

``refusal_of`` is the one place an exception becomes a refusal, so the one
place an authorization refusal is audited.
"""

import logging
from dataclasses import replace
from typing import Annotated, Any, NotRequired, TypedDict

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpResponse
from pydantic import Field, ValidationError as PydanticValidationError

from hq.platform.core.errors import UpstreamUnavailable

from .answer_fields import Outcome, Pinned
from .input_errors import django_refusal, pydantic_refusal
from .record_errors import HostRefusal, Refused
from .refusal_codes import Code, Door
from .security import AuthorizationError, InsufficientScope, Principal
lazy from .approvals import RefusedHold
lazy from .denials import record_denial
lazy from .integration_specs import CapabilitySpec
lazy from .refusal_pointers import RefusalPointers
lazy from .routes import reverse
lazy from .site import site_url

logger = logging.getLogger("severino.capabilities")


# A change's doors: a read takes no retry key and is never held.
_WRITE_DOORS = (Door.RETRY_KEY, Door.HOLD, Door.DECISION)


def capability_doors(spec: CapabilitySpec | None) -> tuple[Door, ...]:
    """The doors a call of ``spec`` passes, from what it declares; every capability's for None, a call by name."""

    if spec is None:
        return (
            Door.CAPABILITY,
            Door.NAME,
            Door.TARGETED,
            Door.UNTARGETED,
            Door.STALE_WRITE,
            *_WRITE_DOORS,
        )
    return call_doors(
        targeted=bool(spec.target),
        stale_write=spec.checks_stale,
        changes=spec.effect.changes,
    )


def call_doors(*, targeted: bool, stale_write: bool, changes: bool) -> tuple[Door, ...]:
    """The doors a call of a capability declared so passes: each kind of call the API document names."""

    doors = [Door.CAPABILITY, Door.TARGETED if targeted else Door.UNTARGETED]
    if stale_write:
        doors.append(Door.STALE_WRITE)
    if changes:
        doors.extend(_WRITE_DOORS)
    return tuple(doors)


def _loggable(value: object) -> str:
    """``value`` as part of one log line, whatever the request put in it: its repr, with no line break."""

    return repr(value).replace("\n", "\\n")


# Each part of a refusal, a named alias, so every refusal the API document
# narrows (its codes, whether it waits) says each part once.
type RefusalCode = Annotated[
    str, Field(description="Which cause, from HQ's table of codes (docs/API.md, Errors). Branch on the status.")
]
type RefusalMessage = Annotated[
    str, Field(description="HQ's sentence for the refusal, naming no value the request carried.")
]


class NextCall(TypedDict):
    """A call that gets past a refusal: an MCP tool and its arguments, which
    the machine API serves as the route of that name."""

    tool: Annotated[str, Field(description="The MCP tool's name.")]
    arguments: Annotated[dict[str, Any], Field(description="The tool's arguments, as its input schema names them.")]


class InputProblem(TypedDict):
    """One field that was wrong and why, as Pydantic reports it."""

    type: Annotated[str, Field(description="Pydantic's error type.")]
    loc: Annotated[list[str | int], Field(description="Where in the request it is.")]
    msg: Annotated[str, Field(description="Pydantic's sentence for it.")]


class RecordProblem(TypedDict):
    """One record of a document HQ refused, and why."""

    errors: Annotated[list[str], Field(description="Each problem the record has.")]
    doc_id: NotRequired[Annotated[str, Field(description="The doc it is, for a vault sync.")]]
    kind: NotRequired[Annotated[str, Field(description="The kind of record it is.")]]
    index: NotRequired[Annotated[int, Field(description="Its place among the records of its kind, from 0.")]]
    slug: NotRequired[Annotated[str, Field(description="The slug it names.")]]


type RefusalDetails = Annotated[
    RefusalPointers
    | Annotated[list[InputProblem], Field(description="For `invalid_input`, each field that was wrong and why.")]
    | Annotated[
        dict[str, list[str]],
        Field(description="For `invalid_input` or `not_found`, each field a record refused, with its error codes."),
    ]
    | Annotated[list[RecordProblem], Field(description="Each record of a document refused.")],
    Field(description="What gets past the refusal, where something does."),
]
type RetryAfter = Annotated[
    int, Field(ge=1, description="Whole seconds until asking again can succeed; the `Retry-After` header repeats it.")
]


# The envelope every door answers a refusal in, typed once: the API document
# and the MCP tools' output schema both derive theirs from it.
class ErrorDetail(TypedDict):
    code: RefusalCode
    message: RefusalMessage
    details: NotRequired[RefusalDetails]
    retry_after: NotRequired[RetryAfter]


class RefusalEnvelope(TypedDict):
    ok: Annotated[Outcome, Pinned(value=False)]
    error: Annotated[ErrorDetail, Field(description="Why HQ refused, and what gets past it.")]


def next_call(tool: str, **arguments: Any) -> NextCall:
    """The call that gets past a refusal, as a refusal's ``details.next`` carries it:
    an MCP tool and its arguments, which the machine API serves as the route of that name."""

    return {"tool": tool, "arguments": arguments}


def refusal_of(raised: Exception, *, name: str = "", principal: Principal | None = None) -> Refused:
    """The refusal ``raised`` running ``name`` stands for.

    Given the ``principal`` it refused, an authorization refusal or a held call
    that could not wait is recorded once, here. ``Principal.require`` records
    nothing, since ``permits`` asks it to decide what to draw.
    """

    refused = _mapped(raised, name)
    if principal is not None and isinstance(raised, (AuthorizationError, RefusedHold)):
        record_denial(
            interface=principal.interface,
            actor=principal.actor,
            capability=name,
            reason=refused.code,
            device=principal.device,
        )
    return refused


def refusal_response(refused: Refused) -> HttpResponse:
    """A refusal as the whole response, for a post no page is drawn for: its sentence, at its status."""

    return HttpResponse(refused.said, status=refused.status, content_type="text/plain; charset=utf-8")


def wants_scope(scope: str) -> RefusalPointers:
    """What gets past a token without ``scope``: the permission, and the rows
    of the Agents page, where an operator grants it to the token's client."""

    return {"scope": scope, "grant_url": site_url(f"{reverse('agent_policy')}#agents")}


def _mapped(exc: Exception, name: str) -> Refused:
    if isinstance(exc, PydanticValidationError):
        found = pydantic_refusal(name, exc.errors())
        return Refused(found.message, code=Code.INVALID_INPUT, details=found.details)
    if isinstance(exc, DjangoValidationError):
        found = django_refusal(name, exc)
        # Only fields naming records that are not there: the call names a missing record.
        codes = [code for named in found.details.values() for code in named]
        missing = bool(codes) and all(code == Code.NOT_FOUND for code in codes)
        return Refused(found.message, code=Code.NOT_FOUND if missing else Code.INVALID_INPUT, details=found.details)
    if isinstance(exc, InsufficientScope):
        return replace(exc.refused, details=wants_scope(exc.scope))
    if isinstance(exc, HostRefusal):
        return exc.refused
    subject = name or "This request"
    if isinstance(exc, UpstreamUnavailable):
        # Every reader of a service outside HQ raises this for one that did
        # not answer (``http_read.UNREACHABLE``), whichever call reached it.
        logger.warning(
            "%s could not reach a service outside HQ: %s",
            _loggable(subject),
            _loggable(exc),
            extra={"event": "capability.upstream_unavailable"},
        )
        return Refused(
            f"{subject} could not reach a service outside HQ. Try again later.", code=Code.UPSTREAM_UNAVAILABLE
        )
    # Neither handler nor dependency exception text crosses an adapter. It can
    # contain argument names, provider responses, paths, or values from the
    # request, so it stays in the log. The name is registry-owned and safe.
    if isinstance(exc, ValueError):
        # How a domain refuses a command it cannot act on, short of a HostRefusal.
        logger.warning(
            "%s was rejected: %s", _loggable(subject), _loggable(exc), extra={"event": "capability.rejected"}
        )
        return Refused(f"{subject} could not be executed.", code=Code.REJECTED)
    logger.error(
        "%s could not be executed: %s",
        _loggable(subject),
        _loggable(exc),
        exc_info=exc,
        extra={"event": "capability.failed"},
    )
    return Refused(f"{subject} could not be executed.", code=Code.OPERATION_FAILED)
