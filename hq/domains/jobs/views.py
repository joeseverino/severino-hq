"""Where a job says what it is doing, and where they are all listed."""

from datetime import timedelta
from functools import cached_property
from typing import override

from django.http import Http404
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.generic import TemplateView, View

from hq.platform.application.asks import AskMixin
from hq.platform.application.command_routes import RouteNamed
from hq.platform.application.entity_links import entity_link
from hq.platform.application.list_pages import ListPageMixin
from hq.platform.application.pages import PageAction, PageBadge, RecordPageMixin
from hq.platform.application.references import Kind
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, Field, Row
from hq.platform.application.tone import Tone
lazy from hq.domains.control_plane.models import OperationRequest
lazy from hq.platform.application import outbound_work, work_runs
lazy from hq.platform.application.automation_runs import (
    AGAIN,
    apply_action,
    operation_registry,
)
lazy from hq.platform.application.labels import Listed, lower_first, short_run
lazy from hq.platform.application.moments import Span, moment
lazy from hq.platform.application.outbound_work import SUBJECT_FIELD
lazy from hq.platform.application.run_pages import run_context, workflow_for
lazy from hq.platform.application.run_reads import evidence_of
lazy from hq.platform.application.work_runs import RUN, cancel_action, run_word
lazy from hq.platform.application.workflow_pages import instance_of, workflow_context

from .models import LIVE, Job, JobState


def _ran_for(seconds: float | None) -> str:
    """How long a piece of work ran, from the one owner of a run time; "" when unknown."""

    return "" if seconds is None else Span(timedelta(seconds=seconds))


# A run's tone (``JobState``'s) in the notice's own names for it.
NOTICE_TONES = {Tone.SERIOUS: "error", Tone.ATTENTION: "warning"}


def _title(row: dict) -> Cell:
    """What the work is, linked to its page; one with no page names the record
    it acts on beneath. In a narrow box, which has no room for its column, when
    it started follows, telling runs of one name apart."""

    began = Cell(moment=moment(row["created_at"]), muted=True, shows="narrow")
    record = (Cell.of(entity_link(Kind.RESOURCE, row["resource"])),) if row["resource"] and not row["url"] else ()
    return Cell(row["title"], row["url"], role="data", parts=Listed(began, join="spaced"), lines=record)


class JobListView(ListPageMixin, TemplateView):
    """All the work HQ started, its own jobs and every operation it queued, as
    one list: the ``work`` list read, drawn again as any of it moves."""

    resource = "work"
    # The rows are the read's; a job is what an estate fills it with.
    model = Job
    table_empty = "No runs yet."
    table_live = "run"
    template_name = "jobs/job_list.html"
    page_size = 40
    page_title = "Runs"
    table_search_placeholder = "Search runs and results…"
    table_columns = (
        Field("Run", sort="title", kind="prose", value=_title),
        Field(
            "State",
            sort="failed",
            css="key-col",
            kind="status",
            value=lambda row: Cell.state(run_word(row["state_label"])),
        ),
        Field("Started", sort="created_at", value=lambda row: Cell(moment=moment(row["created_at"]))),
        Field("Duration", kind="numeric", value=lambda row: Cell(_ran_for(row["duration_seconds"]))),
        Field("Result", kind="prose", value=lambda row: Cell(row["headline"] or "")),
        Field("Requested by", kind="prose", value=lambda row: Cell(row["by"], cut=bool(row["by"]))),
    )

    @override
    def table_row(self, row, cells):
        return Row(cells, actions=row["actions"], evidence=evidence_of(row) or None)

    @override
    def get_page_actions(self):
        # What a job changed is recorded there.
        return (PageAction("Audit log", reverse("core:audit_list")),)

    @override
    def row(self, item):
        # A run nothing has started ends with its Cancel button, for a reader who may cancel it.
        principal = web_principal(self.request.user)
        action = item["source"] == RUN and cancel_action(
            item["id"], item["kind"], item["playbook"], item["state"], item["effect"], principal
        )
        # The read says an ended run's duration only, so a page drawn now says how long one has run so far.
        if item["state"] == JobState.RUNNING and (started := moment(item["started_at"])):
            item = {**item, "duration_seconds": (timezone.now() - started).total_seconds()}
        return {**item, "actions": (action,) if action else ()}

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # What failed or stopped on its last run, which a later run of the same work has not got past,
        # each state's work under its own word when both are there.
        kinds = work_runs.work_kinds()
        ended = {
            state: [found.title for found in kinds if found.failing and found.state == state]
            for state in work_runs.ENDED_BADLY
        }
        context["ended_badly"] = [(JobState(state).label, titles) for state, titles in ended.items() if titles]
        if context["ended_badly"]:
            (first, _), *rest = context["ended_badly"]
            # The worst state leads ENDED_BADLY, and the banner reads in the tone its run does.
            worst = next(state for state, titles in ended.items() if titles)
            context["ended_badly_tone"] = NOTICE_TONES[JobState(worst).tone]
            said = " or ".join((first, *(lower_first(label) for label, _ in rest)))
            many = sum(len(titles) for _, titles in context["ended_badly"]) > 1
            context["ended_badly_title"] = f"{said} on {'their' if many else 'its'} last run"
        return context


class RunView(RecordPageMixin, TemplateView):
    """One run of a playbook, or one scan of its source: who asked, its
    approval, its lease, how it ended and each task's outcome, from its
    record (``application.run_reads``), beside what ``run_pages`` adds."""

    resource = "runs"
    context_object_name = "run"
    url_kwarg = "pk"
    template_name = "jobs/run_detail.html"
    page_trail = ((JobListView.page_title, reverse_lazy("jobs:list")),)

    @property
    def following_run(self) -> bool:
        return self.record["state"] in LIVE

    @override
    def get_page_title(self):
        return self.record["title"]

    @override
    def get_page_actions(self):
        run = self.record
        playbook = run["playbook"]
        principal = web_principal(self.request.user)
        cancel = cancel_action(run["id"], run["action"], playbook, run["state"], run["effect"], principal)
        # Its playbook again as it was asked (``automation_verdict.run_again``), once it has ended, while that
        # playbook is adopted.
        adopted = not self.following_run and playbook in operation_registry()
        again = PageAction.command(run["kind"], variant=AGAIN, query={AGAIN: str(run["id"])}) if adopted else None
        return tuple(action for action in (apply_action(run), again, cancel) if action is not None)

    @cached_property
    def workflow(self):
        """The workflow the run is a step of, as a link to its page."""

        work = OperationRequest.objects.select_related("instance").get(pk=self.record["id"])
        return workflow_for(work, user=self.request.user)

    @override
    def get_page_trail(self):
        return (*self.page_trail, *(((self.workflow.label, self.workflow.url),) if self.workflow else ()))

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_badges"] = (PageBadge(run_word(self.record["state_label"])),)
        context["page_facts"] = short_run(self.record["id"])
        context["following_run"] = self.following_run
        context.update(run_context(self.record, workflow=self.workflow, user=self.request.user), workflow=self.workflow)
        return context


class WorkflowView(RecordPageMixin, TemplateView):
    """One workflow instance, from the press that started it to its end and
    after: its way and its audit entries (``application.workflow_pages``)."""

    resource = "sequences"
    context_object_name = "instance"
    template_name = "jobs/workflow_detail.html"
    page_trail = ((JobListView.page_title, reverse_lazy("jobs:list")),)

    @cached_property
    def shown(self):
        row = instance_of(self.kwargs["key"])
        return workflow_context(row, self.record["instance"], self.record["url"], user=self.request.user)

    @override
    def get_page_title(self):
        return self.record["about"]

    @override
    def get_page_actions(self):
        return self.shown.get("actions", ())

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self.shown)
        if state := context.get("state"):
            context["page_badges"] = (PageBadge(state),)
        return context


class WorkAskView(AskMixin, View):
    """Where a control asks for declared outbound work, through the work's own
    capability, so a press is authorized and recorded as the API's call is."""

    back_to = "jobs:list"
    runs = RouteNamed()

    @override
    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.capability = kwargs["name"]

    @cached_property
    def work(self):
        work = outbound_work.declared_work().get(self.capability)
        if work is None or not work.offered:
            raise Http404("No such work is declared.")
        return work

    @override
    def target(self) -> str | None:
        return self.request.POST.get(SUBJECT_FIELD, "") if self.work.takes_subject else None
