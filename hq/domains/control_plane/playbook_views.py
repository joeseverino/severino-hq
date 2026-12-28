"""The Playbooks page: the adopted playbooks, their commit, and a newer scanned commit's changes awaiting a decision.

Every value is the catalog's or a scan's (``automation_sources.standing``), so
the host names no procedure, machine or repository.
"""

from functools import cached_property
from typing import override

from django.views.generic import TemplateView

from hq.platform.application.automation_adoption import ADOPT, REJECT, scan_result
from hq.platform.application.automation_findings import worker_problems
from hq.platform.application.automation_sources import (
    SourceStanding,
    decisions,
    entry_url,
    playbook_table,
    scan_notices,
    standing,
)
from hq.platform.application.automation_workers import profile_workers, workers_table
from hq.platform.application.display_words import Code
from hq.platform.application.labels import Listed, say, short_commit
from hq.platform.application.moments import when
from hq.platform.application.page_body import Section
from hq.platform.application.pages import PageMixin
from hq.platform.application.quoted import Quoted
from hq.platform.application.security import web_principal
from hq.platform.application.tables import Cell, Said
from hq.platform.core.writes import CommandPress
lazy from hq.platform.application.asks import FAILED, IDLE
lazy from hq.platform.application.work_runs import NOT_STARTED
lazy from hq.platform.core.templatetags.action_tags import MOST_BESIDE


class PlaybooksView(PageMixin, TemplateView):
    """The adopted catalog, and what to do about a newer scanned commit."""

    page_title = "Playbooks"

    @cached_property
    def sources(self) -> SourceStanding:
        return standing()

    @cached_property
    def principal(self):
        return web_principal(self.request.user)

    @override
    def get_page_actions(self):
        return decisions(self.sources.pending, self.principal, diff=True)

    @override
    def status(self):
        """The commit the playbooks were adopted at, the newer one that waits,
        and whether HQ reaches the repository, from the newest scan that ended,
        so a scan still waiting leaves it standing. A failure says why, then
        when a scan last reached it, so the two never read as one event."""

        sources = self.sources
        catalog, pending, reach = sources.catalog, sources.pending, sources.reach
        stands = waits = None
        found: Said = None
        if catalog:
            commit, branch, adopted = short_commit(catalog.revision), Code(catalog.branch), when(catalog.created_at)
            stands = (
                say(t"Commit {commit} on {branch} by {Quoted(catalog.author)}, adopted {adopted}.")
                if catalog.author
                else say(t"Commit {commit} on {branch}, adopted {adopted}.")
            )
        if pending:
            commit, branch = short_commit(pending.revision), Code(pending.plan.proposal.branch)
            waits = say(t"Commit {commit} on {branch}, waiting for adoption.")
        if reach.state == FAILED:
            # A scan result is kept only by a read that succeeded.
            read = Cell.reading(at=newest.created_at) if (newest := scan_result()) else None
            found = Cell(
                parts=Listed(Cell.toned(reach.note, reach.tone), read, join="spaced"), data={"scan-failed": ""}
            )
        elif self.live:
            # A scan no worker is there to take says what it waits for.
            found = reach.note if reach.word == NOT_STARTED else "Scanning the playbooks…"
        elif reach.state == IDLE:
            found = "No scan yet."
        return stands, waits, found

    follows = "run"

    @property
    @override
    def live(self) -> bool:
        """While the first scan has not ended."""

        return self.sources.reach.live

    @override
    def problems(self):
        """HQ's playbook worker absent, with how to set it up: about no record with a page, so found by its key."""

        return worker_problems(self.principal)

    @override
    def body(self):
        sources, workers = self.sources, workers_table(profile_workers())
        return (
            *(scan_notices(sources.pending) if sources.pending else ()),
            playbook_table(sources.procedures, sources.pending, self.principal),
            Section(workers.label, workers),
        )

    @override
    def get_context_data(self, **kwargs):
        # View diff, Adopt all and Reject all side by side while a commit waits.
        return super().get_context_data(**kwargs) | {"page_beside": MOST_BESIDE if self.sources.pending else ""}


class ProposalDecisionView(CommandPress):
    """Adopt or reject one scan result, or one playbook's change in it (the
    row sends its ``playbook``), through its command, so a press is
    authorized and recorded as the same call through the API. A refusal goes
    back to the audit entry of the scan's read, which says what is wrong with
    the commit."""

    success_url_name = "control_plane:playbooks"

    def refused_to(self):
        scan = scan_result(self.kwargs["proposal"])
        return super().refused_to() if scan is None else entry_url(scan)


class ProposalAdoptView(ProposalDecisionView):
    """Adopt one scan result's changes, or one playbook's: each becomes what its command is built from."""

    submits = ADOPT


class ProposalRejectView(ProposalDecisionView):
    """Reject one scan result, or one playbook's change in it, so it waits no more."""

    submits = REJECT
