"""Every declared workflow's subjects, each read whole by its workflow's
name and its own key (``sequences.SequenceSpec.answer``): the one answer the
API, MCP and each page that draws a workflow share."""

from typing import Any

from .integration_specs import DetailRead, ListRead, ResourceSpec
from .projection import page_of, projection_scope
from .record_errors import RecordNotFound
from .resources import BoundedQuery
from .security import Capability
from .sequences import SequenceAnswer, declared, named


def list_sequences(*, limit: int = 50) -> dict[str, Any]:
    """Every subject of every declared workflow, workflow by workflow."""

    with projection_scope():
        page = page_of([(spec, key) for spec in declared() for key in spec.subjects()], limit)
        return {**page, "items": [spec.answer(key) for spec, key in page["items"]]}


def get_sequence(key: str) -> SequenceAnswer:
    """The way ``<workflow>:<subject>`` names."""

    name, _, subject = key.partition(":")
    with projection_scope():
        spec = named(name)
        if spec is None or subject not in spec.subjects():
            raise RecordNotFound("No workflow's subject answers to that key.")
        return spec.answer(subject)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "sequences",
            "Workflows",
            "Each workflow that crosses outside systems, such as an app update or a deploy, for each subject on "
            "its way: every step in order, as the one record it stands on says, linked to its run. Read-only.",
            Capability.READ,
            listing=ListRead(list_sequences, BoundedQuery, SequenceAnswer),
            detail=DetailRead(get_sequence, SequenceAnswer),
            identifier="key",
        ),
    )
