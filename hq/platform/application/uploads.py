"""The largest body a call may carry, derived from the files its command takes.

Each command's file declares its own largest (``command_fields.Upload``),
which a call sends as base64, and the API and MCP hold each call's body to it.
"""

from functools import cache
from typing import Any, get_args, get_origin, get_type_hints

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
lazy from annotated_types import MaxLen
lazy from pydantic.fields import FieldInfo

from .command_fields import Upload, upload_of
from .integrations import held_graph

# What a call carries beside its files.
FRAMING = 1024 * 1024


def _carried(command: type, name: str, hint: Any) -> tuple[Upload, int] | None:
    """The ``Upload`` a field's files carry and how many one call sends: one,
    or as many as its list holds."""

    if upload := upload_of(hint):
        return upload, 1
    field = FieldInfo.from_annotation(hint)
    if get_origin(field.annotation) not in {list, tuple} or not (upload := upload_of(get_args(field.annotation)[0])):
        return None
    most = [bound.max_length for bound in field.metadata if isinstance(bound, MaxLen)]
    if not most:
        raise ImproperlyConfigured(
            f"{command.__module__}.{command.__qualname__}.{name} takes any number of files. "
            "Give it Field(max_length=...), which says how many one call sends."
        )
    return upload, min(most)


# Read once per command, since its declaration is fixed when HQ starts.
@cache
def _encoded(command: type) -> int:
    """The most bytes of files one call of ``command`` sends as JSON, each base64-encoded."""

    hints = get_type_hints(command, include_extras=True)
    carried = (_carried(command, name, hint) for name, hint in hints.items())
    return sum(upload.max_encoded * count for upload, count in filter(None, carried))


def call_body(name: str) -> int:
    """The most bytes the JSON body of one call of capability ``name`` may carry:
    its files as base64, with the framing around them, or the largest body
    Django reads (``DATA_UPLOAD_MAX_MEMORY_SIZE``) where that is larger."""

    spec = held_graph().capabilities.get(name)
    files = _encoded(spec.command_type) if spec else 0
    return max(files + FRAMING, settings.DATA_UPLOAD_MAX_MEMORY_SIZE)


def largest_call() -> int:
    """The most bytes the JSON body of a call of any capability may carry."""

    return max(map(call_body, held_graph().capabilities), default=settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
