"""The run evidence: what a piece of work shows for itself."""

from typing import Any, Literal

from django import template

from hq.platform.core.part_examples import work
from hq.platform.core.template_parts import Part, Purpose, slotted
lazy from hq.domains.jobs.models import Job
lazy from hq.platform.application import work_runs
lazy from hq.platform.application.asks import Standing
lazy from hq.platform.application.work_runs import WorkRun

register = template.Library()


def run_evidence(evidence: object, layout: Literal["below", "facts", "line"] = "below") -> dict[str, Any]:
    """A run's evidence, or nothing for a row that has none: blocks its row
    moves to its open line, the facts of a run's page, or the entries of the
    open line a declared table draws (``layout="line"``)."""

    return {"evidence": evidence, "facts": layout == "facts", "line": layout == "line"}


slotted(
    Part(
        purpose=Purpose.CONTROLS,
        name="run_evidence",
        about="What a run of automation shows for itself, from a `run_evidence.RunEvidence` or a run's record.",
        rules="""
        What a run of automation shows for itself is `{% run_evidence evidence %}` in a declared row's
        open line (`Row(evidence=)`). That is its machines, its correlation id, its lease while a worker holds it, and
        each task's outcome, each a labeled `row-below` block of the row's open line. Runs draws it in a
        run's row, and a section's rows draw it through `ServiceSection.below`, so a machine's page and
        a playbook's page show a run as Runs does. A run's own page draws the same pieces as its facts,
        `layout="facts"` inside its `{% facts %}`. A section shows it only to a reader who may open Runs
        (`service_context.recent_work`). A section's rows end with what may be done to each record
        through `ServiceSection.actions`, drawn as a row's actions as Runs draws a run's Cancel
        button (`work_runs.cancel_action`); a section none of whose rows has one draws no column
        for them.
        """,
        partial="partials/_run_evidence.html",
        function=run_evidence,
        example=work.RUN_EVIDENCE,
        states={"in-rows": work.RUN_EVIDENCE_IN_ROWS},
    ),
    library=register,
)


@register.filter
def job_run(job: Job) -> WorkRun:
    """A job as the row every list of work draws (``work_runs.job_run``)."""

    return work_runs.job_run(job)


@register.filter
def standing_of(run: WorkRun) -> Standing:
    """How a run stands for a control that follows it (``work_runs.standing_of``)."""

    return work_runs.standing_of(run)
