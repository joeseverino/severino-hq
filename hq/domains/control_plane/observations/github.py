"""Readings of GitHub: each repository the App's installation covers, each
installation and what it grants, the public profile of each account a
sign-in names, and how each dependency update run ended. What a
repository's record holds is docs/Derived-Facts.md#github.

Which repositories is the installation's own list, so choosing them on GitHub
is the configuration. Secrets and variables' values are never read, so the
schema has nowhere to put them; of a log, only a failing step's last lines
are (``JobFailure``).
"""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal, TypedDict

from django.utils.text import get_text_list
from pydantic import Field, StrictInt
from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.display_words import Code
from hq.platform.application.labels import capfirst, say
from hq.platform.application.reasons import Checked
lazy from hq.platform.application import dependency_updates
lazy from hq.platform.application.deploy_outcomes import AWAITING, DEPLOYING, ENDED_STATES, outcome, standing
lazy from hq.platform.application.moments import moment, since_when, when
lazy from hq.platform.application.ui import counted

from .. import github_permissions
from ..permissions import GitHub
from .contract import Instant, ObservationRecord, ObservationSpec, ReadingPart, Stamp

PROVIDER = "github_app"
REPOSITORY_KIND = "github.repository"
# Read in the same pass as each repository, and carried with it.
WORKFLOW_RUN_KIND = "github.workflow_run"
PULL_REQUEST_KIND = "github.open_pull_request"
REPOSITORY_KINDS: tuple[str, ...] = (REPOSITORY_KIND, WORKFLOW_RUN_KIND, PULL_REQUEST_KIND)
# How often each repository is read in full when GitHub's change query sees
# nothing new: the bound on how stale what the query cannot see gets (alerts,
# variables, runners, environments, branch rules, access, artifacts).
FULL_READ_EVERY = timedelta(hours=1)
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
# The event GitHub sends as a code scanning alert is raised, fixed, dismissed
# or reopened, whose ref names the pull request whose merge it was found on.
CODE_SCANNING_ALERT_EVENT = "code_scanning_alert"

# Refusable one at a time: a private repository on a free plan has no code
# scanning, and that should not hide its pull requests.
CODE_SCANNING = ReadingPart("code_scanning", "Code scanning alerts", requires=(GitHub.CODE_SCANNING_ALERTS_READ,))
DEPENDABOT = ReadingPart("dependabot", "Dependabot alerts", requires=(GitHub.DEPENDABOT_ALERTS_READ,))
# GitHub calls this secret scanning, and its permission keeps GitHub's name. The
# part is named for what it finds, leaked credentials, because this vocabulary
# reaches the topology, which carries no such word.
LEAKED_CREDENTIALS = ReadingPart(
    "leaked_credentials", "Leaked credential alerts", requires=(GitHub.SECRET_SCANNING_ALERTS_READ,)
)
BRANCH_RULES = ReadingPart("branch_rules", "Branch rules", requires=(GitHub.ADMINISTRATION_READ,))
ENVIRONMENTS = ReadingPart("environments", "Environments", requires=(GitHub.ADMINISTRATION_READ,))
RUNNERS = ReadingPart("runners", "Self-hosted runners", requires=(GitHub.ADMINISTRATION_READ,))
IMAGES = ReadingPart("images", "Container images", requires=(GitHub.PACKAGES_READ,))
ACCESS = ReadingPart("access", "Access and Actions policy", requires=(GitHub.ADMINISTRATION_READ,))
VARIABLES = ReadingPart("variables", "Actions variables", requires=(GitHub.VARIABLES_READ,))
# Each workflow's ``uses:`` lines and the commit each tag names now: what a
# pinning fix replaces them with.
WORKFLOW_PINS = ReadingPart("workflow_pins", "Workflow action pins", requires=(GitHub.CONTENTS_READ,))
# Of a repository opted in to updates: each app's Compose files, the open
# Dependency Dashboard, and the images each update moves.
COMPOSE = ReadingPart("compose", "Compose apps", requires=(GitHub.CONTENTS_READ, GitHub.ISSUES_READ))
# A failing job's step log, refused one job at a time while the checks read.
JOB_LOGS = ReadingPart("job_logs", "Failed job logs", requires=(GitHub.ACTIONS_READ,))
# Of each open pull request, what GitHub's GraphQL answers in one query per
# repository: its merge state, its review decision and every check on its head,
# commit statuses among them.
PULL_STATES = ReadingPart(
    "pull_states",
    "Merge, review and check states",
    requires=(GitHub.PULL_REQUESTS_READ, GitHub.CHECKS_READ, GitHub.COMMIT_STATUSES_READ),
)
PARTS = (
    CODE_SCANNING,
    DEPENDABOT,
    LEAKED_CREDENTIALS,
    BRANCH_RULES,
    ENVIRONMENTS,
    RUNNERS,
    IMAGES,
    ACCESS,
    VARIABLES,
    WORKFLOW_PINS,
    COMPOSE,
    JOB_LOGS,
)
# The most Compose files a record keeps, which the controller reads from the
# record's schema in the bridge contract.
COMPOSE_KEPT = 500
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


class Collaborator(ObservationRecord):
    login: str
    role: str = ""


class DeployKey(ObservationRecord):
    # Its owner's name for it ("example-pull on example-host"), said as written.
    title: Annotated[str, Checked(Code)] = ""
    read_only: bool = False
    last_used: Stamp = None
    created_at: Stamp = None


# A feature's status, as GitHub's security_and_analysis answers it; None where
# GitHub answered no status.
FeatureStatus = Literal["enabled", "disabled"] | None


class Security(ObservationRecord):
    """Each feature of GitHub's ``security_and_analysis`` HQ reads, by
    GitHub's own name; one the plan does not offer is absent.

    Declared here so the bridge's door takes the names as the contract's own,
    though several hold the word "secret": each holds only a status.
    """

    advanced_security: FeatureStatus = None
    code_security: FeatureStatus = None
    dependabot_security_updates: FeatureStatus = None
    secret_scanning: FeatureStatus = None
    secret_scanning_push_protection: FeatureStatus = None
    secret_scanning_non_provider_patterns: FeatureStatus = None
    secret_scanning_validity_checks: FeatureStatus = None
    secret_scanning_ai_detection: FeatureStatus = None
    secret_scanning_delegated_alert_dismissal: FeatureStatus = None
    secret_scanning_delegated_bypass: FeatureStatus = None


class RepositoryAccess(ObservationRecord):
    """Who and what can reach a repository, and how its Actions may run."""

    visibility: str = ""
    collaborators: tuple[Collaborator, ...] = ()
    deploy_keys: tuple[DeployKey, ...] = ()
    allowed_actions: str = ""
    pinning_required: bool = False
    # The workflow token's default permission, GitHub's word for it: a name
    # the door would strike, holding only one of two words.
    token: Literal["read", "write"]
    token_approves_reviews: bool = False
    vulnerability_alerts: bool = False
    # None where the plan offers none of the features, which is not "off".
    security: Security | None = None


class PullFile(ObservationRecord):
    """One file a pull request changes."""

    path: str = ""
    status: str = ""
    additions: int = 0
    deletions: int = 0
    # The app whose directory, ``compose/<app>/``, holds it at any depth, or
    # "" for a file outside every app's.
    app: str = ""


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


class Checks(ObservationRecord):
    """A commit's checks, each standing as its last run did, and why each
    failing job of a workflow run failed, by the job's name."""

    state: str = ""
    total: int = 0
    failing: list[str] = []
    running: int = 0
    names: list[str] = []
    failures: dict[str, JobFailure] = Field(default={}, max_length=FAILURES_KEPT)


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


class CodeScanningAlert(ObservationRecord):
    """One code scanning alert as its event says it stands, in GitHub's words,
    with its page."""

    state: str = ""
    url: str = ""


class DeploymentStatus(ObservationRecord):
    """One deployment's newest status as its event says it, in GitHub's
    words: the environment it went to, the run or the image its payload
    names, its state, what its description says and the page of its log."""

    environment: str = ""
    run: str = ""
    image: str = ""
    state: str = ""
    description: str = ""
    url: str = ""


class WorkflowRun(ObservationRecord):
    """One workflow run as its event says it stands, in GitHub's words: the
    workflow, the branch and the event it ran for, where it is and what it
    came to, its page, and when it began and last changed."""

    name: str = ""
    branch: str = ""
    event: str = ""
    status: str = ""
    conclusion: str = ""
    url: str = ""
    created_at: Stamp = None
    updated_at: Stamp = None


class CheckSuite(ObservationRecord):
    """One app's checks of a commit as its event says they ended, in GitHub's words."""

    status: str = ""
    conclusion: str = ""


class PullRequest(ObservationRecord):
    """One pull request as its event says it stands, in GitHub's words: what
    happened to it, its number, title, page and author, whether it is a
    draft, open or closed, its branches, the label the event added or
    removed, and when it was opened and last changed."""

    action: str = ""
    number: int = 0
    title: str = ""
    url: str = ""
    author: str = ""
    draft: bool = False
    state: str = ""
    branch: str = ""
    base_branch: str = ""
    label: str = ""
    created_at: Stamp = None
    updated_at: Stamp = None


class Push(ObservationRecord):
    """One push as its event says it: the ref it moved, when, and the commit
    it moved it to, by its page, its message's subject line, its author's
    login and name, and its time."""

    ref: str = ""
    pushed_at: Stamp = None
    url: str = ""
    message: str = ""
    author: str = ""
    author_name: str = ""
    date: str = ""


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


class PullRequestRecord(ObservationRecord):
    """One open pull request. ``check_runs`` is every check on its head, and
    ``mergeable_state`` and ``review_state`` GitHub's own words for whether it
    can merge and where its review stands (``github_pulls.go``). ``checks`` is
    the same checks with why each failing job failed, None for no head or
    where ``pull_states`` is refused, and
    ``alerts`` the open code scanning alerts on its merge ref, absent where
    they were not read. For an app update's (its branch under one of
    ``GitHubPullBranch``'s prefixes), ``files`` is each file it changes, one page of them, and
    ``changed_files`` how many GitHub says it changes; they are None and 0
    for any other. ``apps`` is each app whose directory it changes, in a
    repository opted in to updates, and None otherwise (``github_compose.go``).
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
    # GitHub's merge state (``clean``, ``blocked``, ``behind``, ``dirty``,
    # ``unstable``, ``has_hooks``, ``unknown``) and review decision
    # (``approved``, ``changes_requested``, ``review_required``, or "" where
    # none is asked for).
    mergeable_state: str = ""
    review_state: str = ""
    check_runs: list[CheckRun] = []
    checks: Checks | None = None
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


class WorkflowRunRecord(ObservationRecord):
    """A workflow's newest run on one branch, under the workflow's name now,
    each of its jobs, and why each failing job failed. On the default branch
    a pull request's run is not the branch's; on any other the newest run of
    either is."""

    connection_ref: str
    repository: str
    branch: str = ""
    name: str = ""
    id: int = 0
    event: str = ""
    sha: str = ""
    status: str = ""
    conclusion: str = ""
    url: str = ""
    created_at: Stamp = None
    # When GitHub last changed the run: a re-run moves it, so a completed run
    # still at this instant has the jobs it had (``GitHubRunHeld``).
    updated_at: Stamp = None
    jobs: list[CheckRun] = []
    failures: dict[str, JobFailure] = Field(default={}, max_length=FAILURES_KEPT)
    carried: bool = False
    # Sent without its jobs for a run HQ's plan held at the same
    # ``updated_at``: HQ fills them from its record as it stores the reading
    # (``carry_held``), so no stored run is kept.
    kept: bool = False


class ReleasePull(ObservationRecord):
    """The merged pull request a release's commit came from."""

    number: int = 0
    title: str = ""
    url: str = ""


class Deployment(ObservationRecord):
    """One deployment GitHub records, with its newest status; a release, one
    to production, also with who approved its run and its commit's subject
    and pull request. Where it stands is read from its status as the Deploy
    workflow wrote it, deploy/outcomes.json's standings and outcomes."""

    environment: str = ""
    sha: str = ""
    created_at: Stamp = None
    # Its newest status: GitHub's state, when it was posted, what it says, the
    # log it links and the workflow run that log names.
    state: str = ""
    state_at: Stamp = None
    description: str = ""
    url: str = ""
    run_id: int = 0
    check_failed: bool = False
    # The digest-pinned image its payload names.
    image: str = ""
    # The outcome deploy/outcomes.json names that its deploy reported, and
    # when; "" and None while it reported none.
    outcome: str = ""
    ended_at: Stamp = None
    approved_by: str = ""
    subject: str = ""
    pull_request: ReleasePull | None = None
    # The HQ run its payload names, as an app update's apply makes one.
    run: str = ""
    # Whether an event since the read said its newest status, as HQ lays it over
    # the reading (``github_estate.Repository.deployments``): no controller sends it.
    told: SkipJsonSchema[bool] = False

    @property
    def ended(self) -> bool:
        """Whether its deploy ended: it reported a declared outcome, or GitHub holds an end state."""

        return outcome(self) is not None or self.state in ENDED_STATES

    @property
    def awaiting(self) -> bool:
        """Whether its status says it waits for production's reviewer."""

        return standing(self.state, self.description) == AWAITING

    @property
    def deploying(self) -> bool:
        """Whether its status says it was approved and its deploy is under way."""

        return standing(self.state, self.description) == DEPLOYING

    @property
    def began(self) -> datetime | None:
        """When its deploy began, as the status that said so was posted; None while it has not."""

        return self.state_at if self.deploying else None


# The parts of a repository its readers take by key.


class HeadCommit(TypedDict, total=False):
    sha: str
    message: str
    author: str
    date: Instant
    url: str


class WaitingRun(TypedDict, total=False):
    """A run held for an operator's approval, and the environments it waits on."""

    id: int
    name: str
    status: str
    conclusion: str
    event: str
    branch: str
    sha: str
    url: str
    created_at: Instant
    updated_at: Instant
    environments: list[str]


class PublishedRelease(TypedDict, total=False):
    tag: str
    url: str
    published_at: Instant


class DependabotAlert(TypedDict, total=False):
    number: int
    package: str
    ecosystem: str
    manifest_path: str
    severity: str
    # None where no version fixes it yet.
    first_patched_version: str | None
    url: str


class RunArtifact(TypedDict, total=False):
    name: str
    expires_at: Instant
    sha: str


class BranchRules(TypedDict, total=False):
    pull_request: bool
    reviews: int
    required_checks: list[str]
    blocks_force_push: bool
    blocks_deletion: bool


class DeployEnvironment(TypedDict, total=False):
    name: str
    reviewers: list[str]
    wait_minutes: int
    branches: str


class ActionsRunner(TypedDict, total=False):
    name: str
    status: str
    busy: bool
    labels: list[str]


class PackagedImage(TypedDict, total=False):
    """A container image the running composition names, and the digests of it signed."""

    name: str
    tags: int
    signed: list[str]


class WorkflowPin(TypedDict, total=False):
    """One ``uses:`` line not pinned to a commit; ``sha`` is the commit its
    ref names, or "" where it could not be read."""

    path: str
    uses: str
    action: str
    ref: str
    sha: str


class ComposeImage(TypedDict, total=False):
    """One service's image in an app's Compose files, ``path`` its first.
    ``build`` is whether the service builds it on its host, where ``image`` is
    the name the build tags and no registry holds."""

    path: str
    service: str
    image: str
    build: bool


class HostBuild(TypedDict, total=False):
    """An app with a service built on its host, and each commit from the newest
    that changed its directory to the head, newest first: a host that applied
    one of them builds what a merge does."""

    app: str
    commits: list[str]


class RepositoryRecord(ObservationRecord):
    connection_ref: str
    repository: str
    private: bool = False
    # Read-only on GitHub: nothing more can land in it to protect.
    archived: bool = False
    url: str = ""
    default_branch: str = ""
    pushed_at: Stamp = None
    head: HeadCommit = {}
    checks: Checks = Checks()
    # The check names the newest pull request runs.
    pull_request_checks: list[str] = []
    waiting: list[WaitingRun] = []
    release: PublishedRelease | None = None
    deployments: list[Deployment] = []
    # Open alerts counted by part and severity: ``{"dependabot": {"high": 2}}``.
    # A part that was refused is absent, never zero.
    alerts: dict[AlertPart, AlertCounts] = {}
    # Each open Dependabot alert, None when that part was refused.
    dependabot_alerts: list[DependabotAlert] | None = None
    artifacts: list[RunArtifact] = []
    rules: BranchRules | None = None
    environments: list[DeployEnvironment] = []
    runners: list[ActionsRunner] = []
    images: list[PackagedImage] = []
    access: RepositoryAccess | None = None
    # Names only: a variable's value is never read.
    variables: list[str] | None = None
    # In the workflows and the local composite actions.
    pins: list[WorkflowPin] | None = None
    # Each ``uses:`` of a reusable workflow another repository holds, pinned or
    # not: what it uses in turn is not read here.
    called_workflows: list[str] | None = None
    # Each app's Compose files on the default branch, ``compose/<app>/<file>``,
    # of a repository opted in to updates: empty for any other, or where the
    # Compose part was refused.
    compose: list[str] = Field(default=[], max_length=COMPOSE_KEPT)
    # The login HQ's dependency update run opens its pull requests as, the
    # App's bot, read with the Compose part.
    updater: str = ""
    # Each service of those files as compose-go loads them at the default
    # branch's head (``head``): what a merge pins.
    compose_images: list[ComposeImage] = []
    builds: list[HostBuild] = []
    # What GitHub's change query answered when this record was read, hashed,
    # and when it was read in full: the plan HQ sends the controller.
    fingerprint: str = ""
    read_at: Stamp = None
    # Sent in place of a record the change query found unchanged: the record
    # HQ holds stands (``carry_held``), and none is stored without one.
    carried: bool = False


def carry_held(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The records, each carried one replaced by every record HQ holds of the
    same repository, and by none where HQ holds none, and each kept run with
    the jobs and failures of HQ's record of the same run at the same
    ``updated_at``. A kept run HQ no longer holds so is left out: its jobs are
    unknown, never none, and the next read reports it whole."""

    held: dict[str, list[dict[str, Any]]] = {}
    ran: dict[tuple[Any, ...], Mapping[str, Any]] = {}
    for record in last:
        held.setdefault(str(record.get("repository", "")), []).append(dict(record))
        ran[record.get("repository"), record.get("id"), moment(record.get("updated_at"))] = record
    kept: list[dict[str, Any]] = []
    for record in records:
        if record.get("carried"):
            kept.extend(held.get(str(record.get("repository", "")), ()))
        elif not record.pop("kept", False):
            kept.append(record)
        elif run := ran.get((record.get("repository"), record.get("id"), moment(record.get("updated_at")))):
            kept.append(record | {"jobs": run.get("jobs", []), "failures": run.get("failures", {})})
    return kept


# What GitHub shows anyone, so no credential reads it: the provider is GitHub
# itself, not a connection.
PUBLIC_PROVIDER = "github"
PROFILE_KIND = "github.profile"
# GitHub rations anonymous calls by the hour, and a profile changes slowly, so
# it is read this often and when somebody asks.
_PROFILE_EVERY = timedelta(hours=6)
AVATAR = ReadingPart("avatar", "Profile picture")
# The bounds of a profile record, which the controller reads from the record's
# schema in the bridge contract. GitHub allows an address 60 anonymous calls an
# hour, and one account costs the profile, the stars and the picture, then a
# release call and an advisory call for each watched repository:
# 3 + 2 x WATCHED_KEPT.
WATCHED_KEPT = 15
AVATAR_LENGTH = 90000


class SecurityAdvisory(TypedDict, total=False):
    id: str
    severity: str
    summary: str
    url: str
    published_at: Instant


class WatchedRepository(TypedDict, total=False):
    """One starred repository with its latest release and advisories."""

    name: str
    url: str
    description: str
    language: str
    stars: int
    starred_at: Instant
    release: PublishedRelease | None
    advisories: list[SecurityAdvisory]


class ProfileRecord(ObservationRecord):
    login: str
    name: str = ""
    bio: str = ""
    url: str = ""
    followers: int = 0
    following: int = 0
    public_repos: int = 0
    created_at: Stamp = None
    company: str = ""
    location: str = ""
    website: str = ""
    social: str = ""
    public_gists: int = 0
    hireable: bool = False
    # A ``data:`` URI: a page loads no image from another host.
    avatar: str = Field(default="", max_length=AVATAR_LENGTH)
    # How many repositories the account stars, of which the newest are watched.
    starred: int = 0
    watched: list[WatchedRepository] = Field(default=[], max_length=WATCHED_KEPT)


DEPENDENCY_RUN_KIND = "github.dependency_run"
# Opted-in repositories are updated once a day and when somebody asks.
_DEPENDENCY_RUN_EVERY = timedelta(days=1)
# An account and a repository as a run names them: GitHub's rules, lower-cased.
# The controller reads both from this record's schema in the bridge contract.
OWNER = r"^[a-z0-9-]{1,39}$"
REPOSITORY = r"^([a-z0-9-]{1,39})/[a-z0-9._-]{1,100}$"
# A branch Renovate names, as the hand-off spells one.
BRANCH = r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}$"


# An image and a tag as a Compose file names them (Docker's reference grammar).
IMAGE = r"^[a-z0-9][a-z0-9._/:-]{0,254}$"
TAG = r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$"


class Upgrade(ObservationRecord):
    """One dependency a branch moves, as the run's report says Renovate would
    move it (``controller/host/renovate.go`` readReport)."""

    # The package file it changes, as the repository names it.
    file: str
    # The image it moves (Renovate's ``depName``).
    image: str = Field(pattern=IMAGE)
    # The tag it moves to (``newValue``), "" where it moves a digest alone.
    tag: str = Field(default="", pattern=f"{TAG}|^$")
    # The digest it pins with the tag (``newDigest``), "" where it pins none.
    digest: str = Field(default="", pattern=r"^(sha256:[0-9a-f]{64})?$")
    # Renovate's word for the move (``updateType``): ``major``, ``minor``, ``patch``, ``digest``…
    update_type: str = Field(default="", pattern=r"^([a-zA-Z]{1,39})?$")


class Branch(ObservationRecord):
    """One branch as the run's report says Renovate left it
    (``controller/host/renovate.go`` readReport)."""

    repository: str = Field(pattern=REPOSITORY)
    branch: str = Field(pattern=BRANCH)
    # Renovate's word for what it did with the branch (its ``BranchResult``):
    # ``pr-created``, ``needs-approval``, ``pending``, ``not-scheduled``…
    result: str = Field(pattern=r"^[a-z][a-z-]{0,39}$")
    # The number of the pull request the branch has, None for none.
    pull_request: int | None = None
    # Each image it moves, none from a run before HQ kept them.
    upgrades: list[Upgrade] = Field(default=[], max_length=20)


class DependencyRunRecord(ObservationRecord):
    """One account's update run: what root reported of it, never its log."""

    owner: str = Field(pattern=OWNER)
    repositories: list[Annotated[str, Field(pattern=REPOSITORY)]] = []
    # How the run ended, as root reports it, or ``handed_off``: the controller
    # gave root a token for it and no result has come back yet.
    outcome: str = Field(pattern=r"^(ok|failed|timeout|handed_off)$")
    # None until the run has finished.
    exit_code: int | None
    started_at: Stamp = None
    finished_at: Stamp = None
    # Each branch of its repositories its report names, once it has finished.
    branches: list[Branch] = Field(default=[], max_length=500)


ALLOWANCE_KIND = "github.allowance"
# Others' spend within one hour that is past what the deploy pipeline and the
# dependency update run take of it, a few requests a deploy and some hundreds
# a day: more than that is something else holding the App's key or a token.
OTHERS_SPENT_ATTENTION = 1000


class AllowanceRecord(ObservationRecord):
    """One App installation's hourly REST allowance as a sweep began, and what the sweep spent of it."""

    connection_ref: str
    installation: int
    account: str = ""
    limit: int
    # What GitHub had counted, and had left, before the sweep's first request.
    used: int
    remaining: int
    resets_at: Stamp = None
    started_at: Stamp = None
    # The requests the sweep spent, by GitHub's count of each answer.
    spent: int
    # What everything else spent between the first sweep of this hour HQ can
    # judge and this one: HQ's, set as it stores the reading
    # (with_others_spent), so no controller sends it. None where no earlier
    # sweep of the same hour is held.
    others_spent: SkipJsonSchema[int | None] = None
    others_since: SkipJsonSchema[str | None] = None


WEBHOOK_KIND = "github.webhook"
# The attempts a record holds: the delivery log's newest page, which the
# controller reads a hundred to a page (``github_webhook.go``).
DELIVERIES_READ = 100


class DeliveredExtension(ObservationRecord):
    """One extension's running and latest admitted commits, and where its
    delivery stands: ``stage`` in words, ``stage_state`` as HQ reads it, None
    for one production already runs."""

    plugin: str
    running: str = ""
    admitted: str = ""
    stage: str = ""
    stage_state: str | None = None
    run_url: str = ""


class DeliveryRecord(ObservationRecord):
    """What production runs of each extension, against its latest admission."""

    repository: str
    workflow: str
    branch: str
    production: str
    extensions: tuple[DeliveredExtension, ...] = ()


class Delivery(ObservationRecord):
    """One attempt at delivering an event of the App's webhook, as GitHub's delivery log says it."""

    # The event's guid, which every attempt at it shares and HQ stores the
    # event by (``X-GitHub-Delivery``, ``InboundEvent.delivery_id``).
    guid: str
    event: str
    action: str = ""
    # GitHub's words for the answer ("OK", "failed to connect") and its
    # status code, 0 where nothing answered.
    status: str = ""
    status_code: int = 0
    delivered_at: Stamp = None

    @property
    def answered(self) -> bool:
        """Whether the receiver took it: an answer from 200 to 399, as the
        log's own status filter counts a success."""

        return 200 <= self.status_code < 400

    @property
    def name(self) -> str:
        """The event as HQ names what it stores: its action after a dot."""

        return f"{self.event}.{self.action}" if self.action else self.event


class WebhookRecord(ObservationRecord):
    """What the App's webhook sends and what its newest attempts were: the
    events the App is subscribed to, from ``GET /app``, and its delivery log's
    newest page, from ``GET /app/hook/deliveries``."""

    connection_ref: str
    app: str
    # The account that owns the App, and whether it is an organization: the
    # two the App's settings page is addressed by.
    owner: str
    organization: bool = False
    events: list[str] = []
    # The delivery log's newest page, newest first as GitHub orders it.
    deliveries: list[Delivery] = Field(default=[], max_length=DELIVERIES_READ)


def app_settings(record: Mapping[str, Any]) -> str:
    """The App's settings page on GitHub, where its events are ticked."""

    app, owner = str(record.get("app", "")), str(record.get("owner", ""))
    if not app:
        return ""
    if record.get("organization") and owner:
        return f"https://github.com/organizations/{owner}/settings/apps/{app}"
    return f"https://github.com/settings/apps/{app}"


INSTALLATION_KIND = "github.installation"
# The most repositories a record keeps: every page the controller follows.
INSTALLED_KEPT = 10000


class InstallationRecord(ObservationRecord):
    """One installation of the App: the account it is on, the repositories it
    lets the App reach, from ``GET /installation/repositories``, and the
    permissions it grants, from ``GET /app/installations``."""

    connection_ref: str
    installation: int
    account: str
    # The App's slug, and the installation's settings page on GitHub, where
    # its repositories are chosen and new permissions accepted.
    app: str = ""
    url: str = ""
    # "all" where the installation covers every repository of the account.
    selection: Literal["all", "selected"] = "selected"
    repositories: list[str] = Field(default=[], max_length=INSTALLED_KEPT)
    # Each permission granted, by GitHub's name, and its level. Every name
    # GitHub's schema gives is a declared key, so the bridge's door never takes
    # one (secret_scanning_alerts) for a member named as a secret; a name it
    # does not give stays open, and a level under it is still struck.
    permissions: dict[str, str] = Field(
        default={},
        json_schema_extra={
            "properties": {name: {"type": "string"} for name in github_permissions.NAMES},
            "x-go-type": "map[string]string",
        },
    )


def _installed(record: Mapping[str, Any]) -> str:
    """An installation as one line: "6 repositories · actions write, contents write"."""

    repositories = record.get("repositories") or ()
    shown = get_text_list([str(name).partition("/")[2] or str(name) for name in repositories], "and")
    granted = get_text_list(
        [f"{name} {level}" for name, level in sorted((record.get("permissions") or {}).items())], "and"
    )
    reach = (
        "All repositories"
        if record.get("selection") == "all"
        else counted(len(repositories), "repository", "repositories")
    )
    return " · ".join(said for said in (f"{reach}: {shown}" if shown else reach, granted) if said)


def _installation(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record.get("connection_ref", "")), str(record.get("installation", ""))


def _others(before: Mapping[str, Any] | None, record: Mapping[str, Any]) -> tuple[int | None, str | None]:
    """Others' spend this hour up to ``record``, and since when: the requests
    GitHub counted between two sweeps beyond the first one's own. A pair across
    a reset is in two hours and is not judged."""

    if before is None or not record.get("resets_at") or before.get("resets_at") != record.get("resets_at"):
        return None, None
    then, now = moment(before.get("started_at")), moment(record.get("started_at"))
    if then is None or now is None or then >= now:
        return None, None
    between = int(record.get("used") or 0) - int(before.get("used") or 0) - int(before.get("spent") or 0)
    return max(between, 0) + int(before.get("others_spent") or 0), str(
        before.get("others_since") or before["started_at"]
    )


def with_others_spent(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each allowance record with what others spent of its hour, from the
    same installation's record in the reading last stored."""

    earlier = {_installation(record): record for record in last}
    for record in records:
        record["others_spent"], record["others_since"] = _others(earlier.get(_installation(record)), record)
    return records


def check_word(said: str) -> str:
    """A check's conclusion, status or combined state in the one word every
    page says it in; one GitHub adds is its own name in words."""

    return _CHECK_WORDS.get(said) or capfirst(said.replace("_", " "))


def _run_said(record: Mapping[str, Any]) -> str:
    """A run's conclusion once it has one, else its status, in its word."""

    said = str(record.get("conclusion") or record.get("status") or "")
    return check_word(said) if said else ""


def _allowance(record: Mapping[str, Any]) -> str:
    """The hour as one line: "4,210 of 5,000 left, resets 2:00 PM; HQ spent 12, others 30"."""

    resets = moment(record.get("resets_at"))
    others = record.get("others_spent")
    since = moment(record.get("others_since")) if others is not None else None
    return say(
        t"{int(record.get('remaining') or 0):,} of {int(record.get('limit') or 0):,} left"
        t"{t', resets {when(resets)}' if resets is not None else ''}; HQ spent {int(record.get('spent') or 0):,}"
        t"{t', others {int(others):,}' if others is not None else ''}{t' {since_when(since)}' if since else ''}"
    )


OBSERVATIONS: tuple[ObservationSpec, ...] = (
    ObservationSpec(
        REPOSITORY_KIND,
        PROVIDER,
        "GitHub repository",
        RepositoryRecord,
        requires=(
            GitHub.METADATA_READ,
            GitHub.CONTENTS_READ,
            GitHub.CHECKS_READ,
            GitHub.ISSUES_READ,
            GitHub.PULL_REQUESTS_READ,
            GitHub.ACTIONS_READ,
            GitHub.DEPLOYMENTS_READ,
            GitHub.CODE_SCANNING_ALERTS_READ,
            GitHub.DEPENDABOT_ALERTS_READ,
            GitHub.SECRET_SCANNING_ALERTS_READ,
            GitHub.ADMINISTRATION_READ,
            GitHub.PACKAGES_READ,
            GitHub.VARIABLES_READ,
        ),
        parts=PARTS,
        title=lambda record: str(record.get("repository", "")),
        relation="Built from repository",
        console=lambda record: str(record.get("url", "")),
        from_last=carry_held,
    ),
    ObservationSpec(
        WORKFLOW_RUN_KIND,
        PROVIDER,
        "GitHub workflow run",
        WorkflowRunRecord,
        requires=(GitHub.METADATA_READ, GitHub.ACTIONS_READ, GitHub.CHECKS_READ),
        title=lambda record: f"{record.get('repository', '')} {record.get('branch', '')}: {record.get('name', '')}",
        read_with=REPOSITORY_KIND,
        describe=_run_said,
        relation="Workflow run of",
        console=lambda record: str(record.get("url", "")),
        at=lambda record: str(record.get("created_at") or ""),
        from_last=carry_held,
    ),
    ObservationSpec(
        PULL_REQUEST_KIND,
        PROVIDER,
        "Open pull request",
        PullRequestRecord,
        requires=(
            GitHub.METADATA_READ,
            GitHub.CONTENTS_READ,
            GitHub.PULL_REQUESTS_READ,
            GitHub.CHECKS_READ,
            GitHub.COMMIT_STATUSES_READ,
            GitHub.ACTIONS_READ,
        ),
        parts=(PULL_STATES,),
        title=lambda record: f"{record.get('repository', '')}#{record.get('number', '')}",
        describe=lambda record: str(record.get("title", "")),
        read_with=REPOSITORY_KIND,
        relation="Open pull request of",
        console=lambda record: str(record.get("url", "")),
        from_last=carry_held,
    ),
    ObservationSpec(
        PROFILE_KIND,
        PUBLIC_PROVIDER,
        "GitHub profile",
        ProfileRecord,
        parts=(AVATAR,),
        title=lambda record: str(record.get("login", "")),
        relation="Public profile of",
        console=lambda record: str(record.get("url", "")),
        every=_PROFILE_EVERY,
    ),
    ObservationSpec(
        DEPENDENCY_RUN_KIND,
        PROVIDER,
        "Dependency update run",
        DependencyRunRecord,
        # The token handed to the run: the App's Renovate grant.
        requires=(
            GitHub.CONTENTS_WRITE,
            GitHub.PULL_REQUESTS_WRITE,
            GitHub.ISSUES_WRITE,
            GitHub.COMMIT_STATUSES_WRITE,
            GitHub.WORKFLOWS_WRITE,
            GitHub.DEPENDABOT_ALERTS_READ,
        ),
        title=lambda record: str(record.get("owner", "")),
        describe=lambda record: (
            f"{counted(len(record.get('repositories') or ()), 'repository', 'repositories')}"
            f" · {dependency_updates.seen(str(record.get('outcome', ''))).label}"
        ),
        relation="Dependency updates of",
        at=lambda record: str(record.get("finished_at") or record.get("started_at") or ""),
        every=_DEPENDENCY_RUN_EVERY,
    ),
    ObservationSpec(
        ALLOWANCE_KIND,
        PROVIDER,
        "GitHub hourly allowance",
        AllowanceRecord,
        # GitHub's rate limit answer is free and needs no permission.
        title=lambda record: str(record.get("account", "") or record.get("installation", "")),
        describe=_allowance,
        relation="Hourly allowance of",
        from_last=with_others_spent,
    ),
    ObservationSpec(
        WEBHOOK_KIND,
        PROVIDER,
        "GitHub App webhook",
        WebhookRecord,
        # Two calls a sweep, each the App's own, signed with its key: they
        # need no permission and spend no installation's allowance.
        title=lambda record: str(record.get("app", "")),
        relation="Webhook of",
        console=app_settings,
    ),
    ObservationSpec(
        INSTALLATION_KIND,
        PROVIDER,
        "GitHub App installation",
        InstallationRecord,
        # The installations are the App's own to list; their repositories are
        # listed under a token that reads metadata alone.
        requires=(GitHub.METADATA_READ,),
        title=lambda record: str(record.get("account", "")),
        describe=_installed,
        relation="Installation of",
        console=lambda record: str(record.get("url", "")),
    ),
)
