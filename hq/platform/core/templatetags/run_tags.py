"""How a job stands, as every list of work says it."""

from django import template

lazy from hq.domains.jobs.models import Job
lazy from hq.platform.application import work_runs
lazy from hq.platform.application.asks import Standing
lazy from hq.platform.application.work_runs import WorkRun

register = template.Library()


@register.filter
def job_run(job: Job) -> WorkRun:
    """A job as the row every list of work draws (``work_runs.job_run``)."""

    return work_runs.job_run(job)


@register.filter
def standing_of(run: WorkRun) -> Standing:
    """How a run stands for a control that follows it (``work_runs.standing_of``)."""

    return work_runs.standing_of(run)
