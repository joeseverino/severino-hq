"""A repository's form's way from the press to its servers, declared as a
sequence: the files its workflow writes, the pull request HQ opens of them with
its checks, the merge, and the apply of the head that made, which is that head's
own workflow (``automation_heads.HEAD``)."""

from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any

from hq.domains.control_plane.models import OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .action_links import Press
from .app_update_approval import made_by
from .app_update_flow import checks_read
from .asks import DONE, FAILED, IDLE, RUNNING, Standing
from .automation_heads import HEAD, goes_with, way_of
from .automation_sources import holds, source_head
from .change_flow import approval, head_made
from .quoted import Quoted
from .repository_forms import WORKFLOW, again, form_named, status_of, written
from .sequence_steps import PERSON
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then
from .ui import counted
lazy from .github_estate import CommitChecks, pull_checks, repository_for
lazy from .instance_rows import carried, refusal
lazy from .work_runs import standing


@dataclass(frozen=True)
class Sent:
    """One form sent, as the work filed in its instance says it."""

    filed: Filed

    @property
    def names(self) -> dict[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @cached_property
    def _last(self) -> tuple[OperationRequest, ...]:
        """The work of its last try, newest first: one whose checks failed is tried again on the same workflow."""

        works = self.filed.runs
        first = next((at for at, run in enumerate(works) if "values" in (run.input or {}) and not run.input["run"]), -1)
        return tuple(works[: first + 1])

    @cached_property
    def writes(self) -> tuple[OperationRequest | None, OperationRequest | None]:
        """What started its workflow, and what opened its pull request."""

        since = [run for run in self._last if run.action == OperationRequest.Action.WRITE]
        return (since[-1], since[0] if len(since) > 1 else None) if since else (None, None)

    @cached_property
    def merge(self) -> OperationRequest | None:
        return next((run for run in self._last if run.action == OperationRequest.Action.MERGE), None)


def _files(sent: Sent) -> Read | None:
    start, opens = sent.writes
    if start is None:
        return Read(Standing(IDLE))
    stands, run = standing(start), status_of(start).run_url
    if (refused := refusal(start)) is not None:
        return Read(replace(refused, url=run, ended=start.completed_at))
    if stands.state != DONE:
        return Read(stands)
    if opens is None:
        return Read(Standing(RUNNING, since=stands.since, url=run))
    stands, said = standing(opens), status_of(opens)
    if stands.state != DONE:
        return Read(stands)
    note = counted(said.files, "file")
    return Read(Standing(DONE, note, since=start.created_at, ended=opens.completed_at, url=f"{said.url}/files"))


def _pull_request(sent: Sent) -> Read | None:
    opens = sent.writes[1]
    if opens is None or not (said := status_of(opens)).number:
        return Read(Standing(IDLE))
    if sent.merge is not None or refusal(opens) is not None:
        # HQ merges only a commit whose checks passed; what it would not merge, its merge says.
        since = sent.merge.created_at if sent.merge is not None else opens.completed_at
        return Read(Standing(DONE, f"#{said.number}", ended=since, url=said.url))
    repository = repository_for(sent.names["repository"])
    pulls = repository.pull_requests if repository is not None else ()
    pull = next((each for each in pulls if each.number == said.number), None)
    if pull is None:
        return Read(Standing(RUNNING, since=opens.completed_at, word="Checking…", url=said.url))
    read = checks_read(CommitChecks.of(pull), pull_checks(pull))
    # Its merge is asked for as its checks are read passed, or they have yet to start.
    state = FAILED if read.standing.state == FAILED else RUNNING
    return replace(read, standing=replace(read.standing, state=state, ended=None, url=said.url))


def _merge(sent: Sent) -> Read | None:
    stands = standing(sent.merge) if sent.merge is not None else refusal(sent.writes[1])
    return Read(stands if stands is not None else Standing(IDLE))


def _apply(sent: Sent) -> Read | None:
    """The apply of the setup its merge brings, on that head's own workflow, whose row has the press."""

    made = made_by(sent.merge) if sent.merge is not None else ""
    if not made:
        return Read(Standing(IDLE))
    way = way_of(sent.names["repository"])
    if way is None:
        return None
    if way.waits:
        return goes_with(way)
    if not holds(source_head(), made):
        return Read(Standing(IDLE, word="Waiting for preview"))
    if not holds(way.head, made):
        # It changes no file of the setup, so no preview was asked for.
        return None
    if way.rejected is not None:
        return way.rejected.read
    return Read(way.stands[1] or Standing(DONE, word="Not needed"))


def _again(row: WorkflowInstance) -> Press | None:
    """The form again, holding what it was sent with, once its change stopped before git had it."""

    sent = Sent(Filed(row.key, row))
    start = sent.writes[0]
    form = form_named(sent.names) if start is not None and not (sent.merge and made_by(sent.merge)) else None
    return again(form, (start.input or {}).get("values") or {}) if form is not None and start is not None else None


APPROVAL: StepSpec[Sent] = StepSpec("Change approval", lambda sent: approval(sent.writes[0], sent.filed.held), PERSON)
FILES = StepSpec("Files", _files, GITHUB, asked=PERSON, then=Then(OperationRequest.Action.WRITE, written))
# A check run again on GitHub may pass yet, and HQ then merges it.
PULL_REQUEST = StepSpec("Pull request", _pull_request, GITHUB, asked=FILES, retried=True)
MERGE = StepSpec("Merge", _merge, GITHUB, asked=PULL_REQUEST, then=Then(OperationRequest.Action.MERGE, head_made))
APPLY = StepSpec("Apply", _apply, HOST, asked=MERGE)

# The example estate's forms (``example_estate.form_steps``).
_NEW, _GONE = "example/homelab/new-app/notes", "example/homelab/remove-app/immich"
_MERGED = "example/playbooks/new-app/notes"

FORM = SequenceSpec(
    WORKFLOW,
    (APPROVAL, FILES, PULL_REQUEST, MERGE, APPLY),
    about=lambda sent: str(Quoted(sent.names["title"])),
    subject=lambda filed: Sent(filed) if filed.runs or filed.held else None,
    stands_on=None,
    beside=HEAD.name,
    once_ended=_again,
    needs=lambda sent, _capability: sent.writes[0] is None,
    examples={
        "asked": Example("form-asked", _NEW, APPROVAL, IDLE, APPROVAL, row="approve"),
        "writing": Example("form-writing", _NEW, FILES, RUNNING, row="waiting"),
        "refused": Example("form-refused", _NEW, FILES, FAILED, row="yours", says="Notes is taken"),
        "removing": Example("form-removing", _GONE, PULL_REQUEST, RUNNING, row="waiting"),
        "checks-failed": Example("form-checks-failed", _NEW, PULL_REQUEST, FAILED, row="yours"),
        "waits": Example("form-waits", _MERGED, APPLY, IDLE, APPLY, says="Needs approval"),
        "done": Example("form-done", _MERGED, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a repository's form goes through."""

    return (FORM,)
