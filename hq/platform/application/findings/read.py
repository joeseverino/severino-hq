"""The read of the open problems, as each door that answers one narrows it and tells it."""

from typing import Annotated, Any, Literal, TypedDict, cast

from pydantic import ConfigDict, Field, create_model, with_config

from ..answer_fields import SchemaVersion
from ..describe import Describe
from ..non_empty import RequiredText
from ..projection import MAX_PAGE_SIZE, QUERY, projection_scope
from ..record_errors import RecordNotFound
from ..security import Principal
from ..tone import Tally, Tone
from . import rules
from .derived import raised_findings
from .told import FINDING, Leaving, Told, told

# Built from the declarations, so a type checker reads each as a value.
_SEVERITY: Any = Literal[tuple(tone.value for tone in Tone)]


# The API's query and get_findings' arguments are both this model, so the two
# doors publish one schema and refuse one input in one sentence.
FindingsQuery = create_model(
    "FindingsQuery",
    __config__=QUERY,
    __doc__="What a read of the open problems is narrowed by.",
    rule=(
        RequiredText | None,
        Field(None, description="Only this rule's problems, by its name; absent, every rule's."),
    ),
    severity=(
        _SEVERITY | None,
        Field(None, description="The least severe finding to return: `attention` also returns `serious`."),
    ),
    limit=(
        int | None,
        Field(
            None,
            ge=1,
            le=MAX_PAGE_SIZE,
            description=(
                f"How many problems to return, 1 to {MAX_PAGE_SIZE}, most severe first; the summary still counts "
                "every one."
            ),
        ),
    ),
)


# The shape findings answers in; it moves when that shape does.
FINDINGS_SCHEMA_VERSION = 8


class FindingsSummary(TypedDict):
    """How many problems there are, and how many came back."""

    findings: Annotated[int, Describe("How many problems there are in all, counted before the floor and the limit.")]
    tones: Annotated[dict[str, int], Describe("How many at each tone their urgency is drawn in; a notice is neutral.")]
    returned: Annotated[int, Describe("How many came back in the list.")]
    truncated: Annotated[bool, Describe("Whether the limit held back some that the floor let through.")]


# Closed, the findings within it too: every field is HQ's own, so one a
# serializer adds fails until it is declared here.
@with_config(ConfigDict(extra="forbid"))
class Findings(TypedDict):
    """What ``findings`` answers."""

    schema_version: SchemaVersion
    rule: Annotated[str | None, Describe("The rule the read was narrowed to; null for every rule's.")]
    summary: FindingsSummary
    findings: Annotated[
        list[Annotated[Told, FINDING]],
        Describe("The problems, most severe first, as far as the floor and the limit let through."),
    ]


def findings(*, principal: Principal, **narrowing: object) -> Findings:
    """The open problems, as the machine API answers them."""

    return cast(Findings, narrowed_findings(FINDINGS_SCHEMA_VERSION, FINDING, principal=principal, **narrowing))


def narrowed_findings(version: int, surface: Leaving, *, principal: Principal, **narrowing: object) -> dict[str, Any]:
    """The findings ``narrowing`` keeps, as ``surface`` tells them at its
    shape's ``version``, and the summary of them, for every door that answers
    a read of the open problems.

    The summary still counts every finding, and says whether ``limit`` held
    some back.
    """

    query = FindingsQuery.model_validate(narrowing).model_dump()
    rule: str = query["rule"] or ""
    if rule and rules.rule_for(rule) is None:
        raise RecordNotFound("No finding rule has that name; the findings page lists each rule by its name.")
    limit: int | None = query["limit"]
    floor = Tone(query["severity"]).rank if query["severity"] else len(Tone)
    with projection_scope():
        raised = raised_findings(principal=principal, rule=rule)
        eligible = [finding for finding in raised if finding.severity.rank <= floor]
        kept = told(eligible[:limit], principal, surface)
    return {
        "schema_version": version,
        "rule": rule or None,
        "summary": {
            "findings": len(raised),
            "tones": Tally(finding.urgency for finding in raised).tones,
            "returned": len(kept),
            "truncated": len(kept) < len(eligible),
        },
        "findings": kept,
    }
