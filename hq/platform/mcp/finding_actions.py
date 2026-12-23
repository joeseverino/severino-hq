"""The open problems as ``get_findings`` answers them: each action the tool call that carries it out."""

from typing import Annotated, TypedDict, cast

from pydantic import ConfigDict, with_config

from hq.platform.application.answer_fields import SchemaVersion
from hq.platform.application.describe import Describe
from hq.platform.application.findings.read import FindingsSummary, narrowed_findings
from hq.platform.application.findings.told import AGENT_FINDING, Told
from hq.platform.application.security import Principal

# The shape get_findings answers in, apart from the API's: it moves when this shape does.
AGENT_FINDINGS_SCHEMA_VERSION = 13

# Each finding carries its evidence and every call that acts on it, so an
# answer holds the most severe few unless asked for more, whatever the estate
# and its extensions raise. The API answers every one: its query is the same,
# so absent is the door's to read.
FIRST_FINDINGS = 2


@with_config(ConfigDict(extra="forbid"))
class AgentFindings(TypedDict):
    """What ``get_findings`` answers."""

    schema_version: SchemaVersion
    rule: Annotated[str | None, Describe("The rule the read was narrowed to; null for all rules.")]
    summary: FindingsSummary
    findings: Annotated[list[Annotated[Told, AGENT_FINDING]], Describe("The problems, most severe first.")]


def agent_findings(*, principal: Principal, **narrowing: object) -> AgentFindings:
    """The open problems as ``get_findings`` answers them, the most severe
    ``FIRST_FINDINGS`` without a ``limit``; ``narrowing`` is ``FindingsQuery``'s."""

    if narrowing.get("limit") is None:
        narrowing["limit"] = FIRST_FINDINGS
    return cast(
        AgentFindings,
        narrowed_findings(AGENT_FINDINGS_SCHEMA_VERSION, AGENT_FINDING, principal=principal, **narrowing),
    )
