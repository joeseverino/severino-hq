"""What GitHub says of a commit's checks and of an open pull request: each
check, why one failed, and what the pull request waits for, in the words every
page says them in."""

import re
from typing import Annotated, Literal, TypedDict

from pydantic import Field, StrictInt

from .contract import ObservationRecord, Stamp
from .github_access import in_words

# The workflow run an address of it, or of its log, names.
_RUN = re.compile(r"/actions/runs/(\d+)")
# The conclusions that fail a check, a job or a run, as GitHub words them,
# which the controller reads from the bridge contract (GitHubFailingConclusion).
FAILING_CONCLUSIONS: frozenset[str] = frozenset({"failure", "timed_out", "action_required", "startup_failure"})
# Each word GitHub says a check in, a job or a run included: its conclusion
# once it completed, else its status, or the head's combined state.
_CHECK_WORDS = {
    "success": "Passed",
    "failure": "Failed",
    "timed_out": "Timed out",
    "action_required": "Action required",
    "startup_failure": "Failed to start",
    "pending": "Running",
    "in_progress": "Running",
    "queued": "Queued",
    "waiting": "Waiting",
    "requested": "Queued",
}
# The most failing jobs a commit's checks say why of: the causes a failing
# finding shows, and so the logs the controller reads, from the record's schema.
FAILURES_KEPT = 4
# The most annotations one failing job's check run says it with, as GitHub
# lists them, its first page (``github_failures.go``).
ANNOTATIONS_KEPT = 50
# The most logs a failed job's sealed failure logs are read for.
WITHHELD_KEPT = 8
# The parts a record counts open alerts of, by their part names.
AlertPart = Literal["code_scanning", "dependabot", "leaked_credentials"]
# One part's open alerts by severity, as the controller lowercases it. A count
# is a number, never its text: every reader sums them.
AlertCounts = dict[str, Annotated[StrictInt, Field(ge=0)]]


def run_id_of(url: str) -> int:
    named = _RUN.search(url)
    return int(named[1]) if named else 0


def check_word(said: str) -> str:
    """A check's conclusion, status or combined state in the one word every
    page says it in; one GitHub adds is its own name in words."""

    return _CHECK_WORDS.get(said) or in_words(said)


class Annotation(ObservationRecord):
    """One annotation of a failing job's check run: the file and line it
    names, its level (``failure``, ``warning``, ``notice``) and its message,
    in GitHub's words."""

    path: str = ""
    line: int = 0
    level: str = ""
    message: str = ""


class WithheldLog(ObservationRecord):
    """One log a failed job withheld from its public log and sealed: its file
    name and its last lines."""

    name: str = ""
    log: list[str] = []


class JobFailure(ObservationRecord):
    """Why one failing check failed: for a workflow's job, the step it failed
    at, the error GitHub's log of that step marks, the step's last lines of
    output before it, the annotations its check run carries, and what its
    sealed failure logs say where the controller holds their identity; for
    any other check, no step, its output's title as the error and its summary
    as the log. Each is the check's own words, bounded (``github_failures.go``,
    ``github_checks.go``)."""

    step: str = ""
    error: str = ""
    log: list[str] = []
    annotations: list[Annotation] = Field(default=[], max_length=ANNOTATIONS_KEPT)
    withheld: list[WithheldLog] = Field(default=[], max_length=WITHHELD_KEPT)
    # The job's id, 0 for a check no workflow owns: a job that ended never
    # changes, so a later read takes its failure from HQ's plan by this id.
    job: int = 0


class CheckRun(ObservationRecord):
    """One check as its last run stands: a workflow run's job, another app's
    check, or a commit status, in GitHub's words, lower-cased, with when it
    started and finished and its page where GitHub says them."""

    name: str = ""
    status: str = ""
    conclusion: str = ""
    started_at: Stamp = None
    completed_at: Stamp = None
    url: str = ""

    @property
    def run_id(self) -> int:
        """The workflow run its page names, 0 for a check that is no run's job."""

        return run_id_of(self.url)


class PullFile(ObservationRecord):
    """One file a pull request changes."""

    path: str = ""
    # The app whose directory, ``compose/<app>/``, holds it at any depth, or
    # "" for a file outside every app's.
    app: str = ""


class ImageMove(TypedDict, total=False):
    """One service whose image a pull request changes; ``before`` is "" for a
    service it adds."""

    service: str
    before: str
    after: str


class AppChange(TypedDict, total=False):
    """One app whose Compose files an update changes. ``read`` is whether its
    files at base and head both loaded and each image resolved without the
    host's environment; an app read false moves nothing HQ can say."""

    app: str
    read: bool
    images: list[ImageMove]


# What each word of GitHub's MergeStateStatus says a pull request waits for, ""
# where it can merge, GitHub has not worked it out, or its row says why already:
# its checks (``unstable``) or its draft. A word GitHub adds is said in words.
_MERGE_WAITS = {
    "behind": "Behind {base}",
    "dirty": "Conflicts with {base}",
    "blocked": "Merge blocked",
    **dict.fromkeys(("", "clean", "has_hooks", "unknown", "unstable", "draft"), ""),
}
# The same of its PullRequestReviewDecision, "" where no review is asked for.
_REVIEW_WAITS = {
    "review_required": "Review required",
    "changes_requested": "Changes requested",
    **dict.fromkeys(("", "approved"), ""),
}


# What GitHub would refuse a merge for, whatever its checks: MergeStateStatus's
# dirty, "The merge commit cannot be cleanly created", and blocked and draft,
# "The merge is blocked". Its behind is a refusal only where a rule requires
# the branch up to date, which HQ does not read.
type Unmergeable = Literal["", "conflicts", "draft", "review", "blocked"]


class PullRequestRecord(ObservationRecord):
    """One open pull request. ``check_runs`` is every check on its head, none
    where ``pull_states`` is refused, ``failures`` why the failing ones
    failed, by name, and ``mergeable_state`` and ``review_state`` GitHub's own
    words for whether it can merge and where its review stands
    (``github_pulls.go``). ``alerts`` is the open code scanning alerts on its
    merge ref, absent where they were not read. For an app update's (its
    branch under one of ``GitHubPullBranch``'s prefixes), ``files`` is each
    file it changes, one page of them, and ``changed_files`` how many GitHub
    says it changes; they are None and 0 for any other, or where
    ``pull_states`` is refused. ``apps`` is each app whose directory it changes, in a
    repository opted in to updates, and None otherwise (``github_compose.go``):
    none for one whose every file the default branch already holds as it leaves it.
    """

    connection_ref: str
    repository: str
    number: int = 0
    title: str = ""
    url: str = ""
    # The login that opened it.
    author: str = ""
    draft: bool = False
    created_at: Stamp = None
    updated_at: Stamp = None
    # The head and base commits, and the branches they are the tips of.
    head: str = ""
    base: str = ""
    branch: str = ""
    base_branch: str = ""
    labels: list[str] = []
    # The repository its head branch lives in, owner/name: another
    # repository's for a fork, "" once that fork is gone.
    head_repository: str = ""
    # GitHub's merge state and review decision, lower-cased, "" where it says
    # none (``_MERGE_WAITS``, ``_REVIEW_WAITS``).
    mergeable_state: str = ""
    review_state: str = ""
    check_runs: list[CheckRun] = []
    failures: dict[str, JobFailure] = Field(default={}, max_length=FAILURES_KEPT)
    alerts: dict[AlertPart, AlertCounts] = {}
    files: list[PullFile] | None = None
    changed_files: int = 0
    apps: list[AppChange] | None = None
    # What the update run's artifact problem comment says it could not
    # update, read while its checks fail.
    artifact_problem: list[str] = []
    # Sent in place of a repository's records when the change query found
    # it unchanged (``carry_held``).
    carried: bool = False

    def waits_beside(self, checks: str) -> tuple[str, ...]:
        """What it waits for in GitHub's answer, beside its draft and its
        ``checks`` as they stand, which its row says: GitHub's "blocked" is
        said only where none of them, nor its review, explains it."""

        review = _REVIEW_WAITS.get(self.review_state, in_words(self.review_state))
        merge = _MERGE_WAITS.get(self.mergeable_state, in_words(self.mergeable_state))
        if self.mergeable_state == "blocked" and (review or self.draft or checks in ("failure", "pending")):
            merge = ""
        return tuple(filter(None, (merge.format(base=self.base_branch or "its base branch"), review)))

    def unmergeable(self, checks: str) -> Unmergeable:
        """What GitHub would refuse to merge it for as it stands, "" where it
        would merge it, or where its ``checks`` as they stand say why not."""

        if self.mergeable_state == "dirty":
            return "conflicts"
        if checks in ("failure", "pending"):
            return ""
        if self.draft or self.mergeable_state == "draft":
            return "draft"
        if self.mergeable_state != "blocked":
            return ""
        return "review" if self.review_state in ("review_required", "changes_requested") else "blocked"
