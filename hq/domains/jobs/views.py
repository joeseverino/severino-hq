"""Where a job says what it is doing, and where they are all listed."""

from dataclasses import replace
from functools import cached_property
from typing import Any, Literal, override

from django.http import Http404
from django.urls import reverse_lazy
from django.utils.text import Truncator
from django.views.generic import TemplateView, View

from hq.platform.application.action_links import Press
from hq.platform.application.asks import AskMixin, declared_word
from hq.platform.application.command_routes import RouteNamed
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.page_body import Notice
from hq.platform.application.pages import PageAction, PageBadge
from hq.platform.application.record_pages import RecordPageMixin
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.sequence_reads import INSTANCES
from hq.platform.application.tables import Cell, Field, Row
from hq.platform.application.tone import Tone
lazy from hq.domains.control_plane.models import OperationRequest
lazy from hq.platform.application import outbound_work, work_runs
lazy from hq.platform.application.automation_adoption import operation_registry
lazy from hq.platform.application.automation_findings import worker_problems
lazy from hq.platform.application.automation_runs import (
    AGAIN,
    preview_actions,
)
lazy from hq.platform.application.labels import Listed, short_run
lazy from hq.platform.application.moments import moment
lazy from hq.platform.application.outbound_work import SUBJECT_FIELD
lazy from hq.platform.application.run_pages import run_sections, workflow_for
lazy from hq.platform.application.run_reads import evidence_of
lazy from hq.platform.application.url_query import with_query
lazy from hq.platform.application.work_runs import NOT_STARTED, cancel_action, run_word, worked_for
lazy from hq.platform.application.workflow_pages import workflow_page

from .models import LIVE, Job, JobState

# A run's tone (``JobState``'s) in the notice's own names for it.
NOTICE_TONES: dict[Tone, Literal["error", "warning"]] = {Tone.SERIOUS: "error", Tone.ATTENTION: "warning"}


def _title(row: dict) -> Cell:
    """What the work is, linked to its page. In a narrow box, which has no
    room for its column, when it started follows, telling runs of one name apart."""

    began = Cell(moment=moment(row["created_at"]), muted=True, shows="narrow")
    return Cell(row["title"], row["url"], role="data", parts=Listed(began, join="spaced"))


def _result(row: dict, **drawn: Any) -> Cell:
    """What a workflow says of how it stands, held to a line or two; its page has the whole."""

    return Cell(Truncator(row["said"]).chars(120), **drawn)


def _workflow(row: dict) -> Cell:
    """``_title``, in a box too narrow for its result's column with that
    beneath it, but for one that went well: that is in its open row."""

    told = row["said"] and row["tone"] != Tone.GOOD
    lines = (_result(row, muted=True, shows="narrow"),) if told else ()
    return replace(_title({**row, "created_at": row["opened_at"]}), lines=lines)


# The flag that shows the work behind the workflows, and Runs' columns without it.
EVERYTHING = "everything"
WORKFLOWS = (
    Field("Run", kind="prose", value=_workflow),
    Field(
        "State",
        sort="open",
        css="key-col",
        kind="status",
        value=lambda row: Cell.toned(declared_word(row["state_label"], row["tone"]), row["tone"]),
    ),
    Field("Result", kind="prose", value=_result),
    Field("Asked", sort="opened_at", value=lambda row: Cell(moment=moment(row["opened_at"]))),
    Field("Took", kind="numeric", value=lambda row: Cell(worked_for(row["duration_seconds"]))),
    Field("Asked by", kind="prose", value=lambda row: Cell(row["asked_by"] or "HQ")),
)


class JobListView(ListPageMixin, TemplateView):
    """Runs: each time through a workflow (``workflow_runs``), or with
    ``EVERYTHING`` on, HQ's own jobs and every operation it queued (``work``),
    drawn again as any of it moves."""

    resource = INSTANCES
    # The rows are the read's; a job is what an estate fills it with.
    model = Job
    table_empty = "No runs yet."
    table_live = "run"
    page_size = 40
    page_title = "Runs"
    table_search_placeholder = "Search runs…"
    work_columns = (
        Field("Run", sort="title", kind="prose", value=_title),
        Field(
            "State",
            sort="failed",
            css="key-col",
            kind="status",
            value=lambda row: Cell.state(run_word(row["state_label"])),
        ),
        Field("Asked", sort="created_at", value=lambda row: Cell(moment=moment(row["created_at"]))),
        Field("Duration", kind="numeric", value=lambda row: Cell(worked_for(row["duration_seconds"]))),
        Field("Result", kind="prose", value=lambda row: Cell(row["headline"] or "")),
        Field("Requested by", kind="prose", value=lambda row: Cell(row["by"], cut=bool(row["by"]))),
    )

    @property
    @override
    def table_columns(self):
        return WORKFLOWS if self.resource == INSTANCES else self.work_columns

    @override
    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        if request.GET.get(EVERYTHING):
            self.resource = "work"

    @override
    def table(self):
        table, on = super().table(), self.resource != INSTANCES
        everything = {"name": EVERYTHING, "label": "Everything HQ did", "selected": on}
        return {**table, "toggles": [everything, *table["toggles"]], "active_count": table["active_count"] + on}

    @override
    def table_row(self, row, cells):
        return Row(cells, actions=row["actions"], evidence=evidence_of(row) or None) if "actions" in row else Row(cells)

    @override
    def get_page_actions(self):
        # What a job changed is recorded there.
        return (PageAction("Audit log", reverse("core:audit_list")),)

    @override
    def row(self, item):
        if self.resource == INSTANCES:
            return item
        # A run nothing has started ends with its Cancel button, for a reader who may cancel it.
        action = cancel_action(item, web_principal(self.request.user))
        return {**item, "actions": (action,) if action else ()}

    @override
    def body(self):
        # What failed or stopped on its last run, which a later run of the same work has not got past.
        kinds, listed = work_runs.work_kinds(), reverse("jobs:list")
        ended = {
            JobState(state): [
                PageAction(
                    # A button keeps its line, so its name fits the narrowest screen.
                    Truncator(found.title).chars(32),
                    with_query(listed, {EVERYTHING: "on", "kind": found.kind}),
                    title=found.title,
                )
                for found in kinds
                if found.failing and found.state == state
            ]
            for state in work_runs.ENDED_BADLY
        }
        return tuple(
            Notice(state.label, None, tuple(named), tone=NOTICE_TONES[state.tone])
            for state, named in ended.items()
            if named
        )


class RunView(RecordPageMixin, TemplateView):
    """One run of a playbook, or one scan of its source: who asked, its
    approval, its lease, how it ended and each task's outcome, from its
    record (``application.run_reads``), beside what ``run_pages`` adds."""

    resource = "runs"
    url_kwarg = "pk"
    page_trail = ((JobListView.page_title, reverse_lazy("jobs:list")),)
    follows = "run"

    @property
    @override
    def live(self) -> bool:
        return self.record["state"] in LIVE

    @override
    def get_page_title(self):
        return self.record["title"]

    @override
    def get_page_actions(self):
        run = self.record
        playbook = run["playbook"]
        cancel = cancel_action(run, web_principal(self.request.user))
        # Its playbook again as it was asked (``automation_verdict.run_again``), once it has ended, while that
        # playbook is adopted.
        adopted = not self.live and playbook in operation_registry()
        again = PageAction.of(Press(run["kind"], given={AGAIN: str(run["id"])}, variant=AGAIN)) if adopted else None
        return tuple(action for action in (*preview_actions(run, self.work), again, cancel) if action is not None)

    @cached_property
    def work(self):
        return OperationRequest.objects.select_related("instance").get(pk=self.record["id"])

    @cached_property
    def workflow(self):
        """The workflow the run is a step of, as a link to its page."""

        return workflow_for(self.work, user=self.request.user)

    @override
    def get_page_trail(self):
        return (*self.page_trail, *(((self.workflow.label, self.workflow.url),) if self.workflow else ()))

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_badges"] = (PageBadge(run_word(self.record["state_label"])),)
        context["page_facts"] = short_run(self.record["id"])
        return context

    @override
    def body(self):
        return run_sections(self.work, self.record, workflow=self.workflow, user=self.request.user)

    @override
    def problems(self):
        """While it has not started because no worker reports, the problem that says how to set one up."""

        waits = self.record["state_label"] == NOT_STARTED
        return worker_problems(web_principal(self.request.user)) if waits else ()


class WorkflowView(RecordPageMixin, TemplateView):
    """One workflow instance, from the press that started it to its end and
    after: its way and its audit entries (``application.workflow_pages``)."""

    resource = "sequences"
    page_trail = ((JobListView.page_title, reverse_lazy("jobs:list")),)

    @cached_property
    def shown(self):
        return workflow_page(self.kwargs["key"], self.record["url"], user=self.request.user)

    follows = property(lambda self: self.shown.follows)
    live = property(lambda self: self.shown.live)

    @override
    def body(self):
        return self.shown.sections

    @override
    def problems(self):
        """None: what is open about it is the step it is at."""

        return ()

    @override
    def get_page_title(self):
        return self.record["about"]

    @override
    def get_page_actions(self):
        return self.shown.actions

    @override
    def get_context_data(self, **kwargs):
        state = self.shown.state
        return super().get_context_data(**kwargs) | {"page_badges": (PageBadge(state),) if state else ()}


class WorkAskView(AskMixin, View):
    """Where a control asks for declared outbound work, through the work's own
    capability, so a press is authorized and recorded as the API's call is."""

    back_to = "jobs:list"
    runs = RouteNamed()

    @property
    @override
    def capability(self) -> str:
        return self.kwargs["name"]

    @cached_property
    def work(self):
        work = outbound_work.declared_work().get(self.capability)
        if work is None or not work.offered:
            raise Http404("No such work is declared.")
        return work

    @override
    def target(self) -> str | None:
        return self.request.POST.get(SUBJECT_FIELD, "") if self.work.takes_subject else None
