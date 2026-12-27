"""How a run ended (the bridge's ``RunOutcome``): the one record a run's result sentence is worded from (``run_evidence.run_said``),
what its playbook stated beside it (``RunStated``), and what it wrote of each machine's changes (``RunPreview``)."""

import json
from collections.abc import Collection
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, TypedDict

from pydantic import Field, with_config

# How long a run HQ gave up on has its worker started for the report its
# journal may hold: a few of the timer's passes. Its call is under way until then.
REPORT_AWAITED = timedelta(hours=1)
# Marks the result of a run whose report came after that, which starts no step after it.
HEARD_LATE = "heard_late"


class Ending(StrEnum):
    """How a run ended, as its worker saw it or as HQ ended it without one."""

    SUCCEEDED = "succeeded"
    TASK_FAILED = "task_failed"
    UNREACHABLE = "unreachable"
    KEY_REFUSED = "key_refused"
    ERRORED = "errored"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    PAUSED = "paused"
    LEASE_LOST = "lease_lost"
    REFUSED = "refused"
    UNKNOWN = "unknown"


@with_config(extra="forbid")
class RunOutcome(TypedDict):
    """How a run ended, as its worker saw it, which HQ words its result from."""

    ending: Annotated[
        Ending,
        Field(
            description="How it ended: its playbook ran to the end; a task failed or a machine could not be "
            "reached, which task and host name; a machine refused the key of its login, which host and message "
            "name; Ansible stopped it with an error before any task failed; it ran past its timeout; HQ cancelled "
            "it, or asked it to stop because its asker is paused or blocked; its lease could not be renewed; it "
            "could not be started; or its worker stopped before it reported."
        ),
    ]
    task: Annotated[str, Field(max_length=200, description="The task that failed first; empty unless a task failed.")]
    host: Annotated[
        str,
        Field(
            max_length=253,
            description="The machine it failed on, could not reach or that refused its login's key; empty for "
            "any other ending.",
        ),
    ]
    message: Annotated[
        str,
        Field(
            max_length=500,
            description="The ending's own words, as written: the result its playbook stated, Ansible's error, why "
            "it could not start, why its lease was lost or the login whose key was refused; empty for any other "
            "ending.",
        ),
    ]


type StatedText = Annotated[
    str,
    Field(
        max_length=500,
        description="One text a playbook stated: a member's name or value in a record.",
    ),
]
type StatedMachine = Annotated[
    str, Field(max_length=253, description="A machine of the run, as its input's hosts name it.")
]
type StatedKind = Annotated[str, Field(max_length=100, description="A kind of reading, by its name.")]
type StatedValue = Annotated[
    StatedText | int | float | bool | list[StatedValue] | dict[StatedText, StatedValue] | None,
    Field(description="A value in a stated record, at any depth.", json_schema_extra={"x-go-type": "any"}),
]
type StatedRecord = Annotated[
    dict[StatedText, StatedValue],
    Field(
        description="One record of a reading, its shape the kind's.", json_schema_extra={"x-go-type": "map[string]any"}
    ),
]


@with_config(extra="forbid")
class RunStated(TypedDict, total=False):
    """What a playbook stated with set_stats beside its result, keyed by the
    machines of its run alone. Its compact JSON is at most StatedBytes'
    maxLength bytes."""

    readings: Annotated[
        dict[StatedMachine, dict[StatedKind, Annotated[list[StatedRecord], Field(max_length=200)]]],
        Field(
            description="Each machine's readings by kind, each kind a list of records.",
            json_schema_extra={"x-go-type": "map[string]map[string][]map[string]any"},
        ),
    ]


# The most bytes of compact JSON a run's statement may be.
STATED_BYTES = 65536
type StatedBytes = Annotated[
    str,
    Field(
        max_length=STATED_BYTES,
        description="What a run's playbook stated (RunStated) as compact JSON in UTF-8: maxLength is the most bytes "
        "it may be.",
    ),
]

# The most bytes, in UTF-8, of every machine's text of one run's preview together.
PREVIEW_BYTES = 4 << 20
type PreviewText = Annotated[
    str,
    Field(
        max_length=PREVIEW_BYTES,
        description="Ansible's output of what the run's playbook changes on one machine, or would change in check "
        "mode. With every other machine's in the run, at most maxLength bytes of UTF-8.",
    ),
]
type RunPreview = Annotated[
    dict[StatedMachine, PreviewText],
    Field(
        description="Each machine's file its playbook wrote in the worker's preview directory, keyed by the machines "
        "of its run alone, each whole.",
        json_schema_extra={"x-go-type": "map[string]string"},
    ),
]

# Where an ended run's result holds how it ended (``ended_as``), and what its
# worker's report left out of its tasks and statements, in a line.
OUTCOME = "outcome"
LEFT_OUT = "left_out"


def ended_as(ending: Ending, *, task: str = "", host: str = "", message: str = "") -> RunOutcome:
    """A ``RunOutcome``, as a worker reports one and as HQ records its own:
    the task and machine it failed on, and the ending's own words."""

    return RunOutcome(ending=ending, task=task, host=host, message=message)


def hold_stated(hosts: Collection[str], stated: RunStated) -> None:
    """Refuse what a run's playbook stated unless it names only ``hosts``,
    the run's own machines, and fits ``StatedBytes``.

    So a run states nothing about a machine it was not asked on: a worker,
    even a compromised one, misstates only the machines of the runs it
    claims.
    """

    if set(stated.get("readings", {})).difference(hosts):
        raise ValueError("A run states only what it found on the machines it was run on.")
    # Measured as ``StatedBytes`` is: compact JSON in UTF-8.
    if len(json.dumps(stated, separators=(",", ":"), ensure_ascii=False).encode()) > STATED_BYTES:
        raise ValueError("What the run's playbook stated is larger than the bridge accepts.")


def hold_preview(hosts: Collection[str], preview: RunPreview) -> None:
    """Refuse what a run's playbook wrote of what it changes unless it names
    only ``hosts``, the run's own machines, and fits ``PreviewText``, for the
    reason ``hold_stated`` gives."""

    if set(preview).difference(hosts):
        raise ValueError("A run hands over only what it changes on the machines it was run on.")
    if sum(len(text.encode()) for text in preview.values()) > PREVIEW_BYTES:
        raise ValueError("What the run's playbook wrote is larger than the bridge accepts.")
