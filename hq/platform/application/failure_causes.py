"""Why a check failed, in the failing tool's own words, from what its job said
(``JobFailure``)."""

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from .check_refusals import Refused, refused

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.github_pulls import JobFailure


def failing_said(failing: Sequence[str], failures: Mapping[str, JobFailure], *first: str) -> tuple[str, str]:
    """Failing checks as every page names them, and why in the failing tool's
    own words: the first of ``first`` that says (an update run's artifact
    problem), else the first failing check's cause (``failure_cause``)."""

    causes = (*first, *(failure_cause(failures[job]) for job in failing if job in failures))
    return ", ".join(failing), next((each for each in causes if each), "")


# What GitHub's log marks a step's end with when the tool said nothing of
# its own: an exit code alone.
_EXITED = re.compile(r"(Process completed|The process '.*' failed) with exit code \d+\.?")
# A vulnerability govulncheck reports, by its id.
VULNERABILITY = re.compile(r"^Vulnerability #\d+: (\S+)")
# A line of a tool's output that says what failed.
_SAYS_FAILED = re.compile(r"\b(error|fatal|panic|failed|failure)\b", re.IGNORECASE)
# The most failure annotations a cause names before it counts the rest.
_ANNOTATIONS_SHOWN = 3
# What a failing check says where nothing it carries says why.
NO_CAUSE = "Cause unknown"


def failure_cause(said: JobFailure) -> str:
    """Why a job failed, in its own words: where its sealed failure logs were
    opened, what they say, since the public log only points at them; else
    what its check run's failure annotations say; else the error GitHub's log
    marks, where it says more than an exit code; else the first line of the
    step's output that says what failed. Empty where none says: the lines
    before a failure are output, not its cause (``JobFailure``)."""

    if withheld := [line.strip() for each in said.withheld for line in each.log]:
        return stated(withheld)
    if (known := refused_by(said)) is not None:
        return known.line
    if annotated := _annotated(said):
        return annotated
    if said.error and not _EXITED.fullmatch(said.error):
        return said.error
    return _said_failed([line.strip() for line in said.log])


def _said_failed(lines: Sequence[str]) -> str:
    """The first of ``lines`` that says what failed, or ""."""

    return next((line for line in lines if _SAYS_FAILED.search(line) or VULNERABILITY.match(line)), "")


def stated(lines: Sequence[str]) -> str:
    """What a failure's own statement of it says (its sealed log, what an
    update run could not update): the line that says what failed, else its last."""

    return _said_failed(lines) or (lines[-1] if lines else "")


def _failures(said: JobFailure) -> list[str]:
    """Each of a job's failure annotations by its message's first line, once,
    leaving out GitHub's own mark of an exit code."""

    messages = (each.message.strip().partition("\n")[0] for each in said.annotations if each.level == "failure")
    return list(dict.fromkeys(message for message in messages if message and not _EXITED.fullmatch(message)))


def refused_by(*failed: JobFailure) -> Refused | None:
    """What ``failed`` refused, where each job's every failure annotation
    states a refusal HQ knows (``check_refusals``); None otherwise."""

    lines = [_failures(each) for each in failed]
    return refused(line for each in lines for line in each) if lines and all(lines) else None


def _annotated(said: JobFailure) -> str:
    """What a job's failure annotations say (``_failures``): the first few, then a count."""

    shown = _failures(said)
    more = f" and {len(shown) - _ANNOTATIONS_SHOWN} more" if len(shown) > _ANNOTATIONS_SHOWN else ""
    return "; ".join(shown[:_ANNOTATIONS_SHOWN]) + more
