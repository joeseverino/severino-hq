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
from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from hq.platform.application.labels import say
lazy from hq.platform.application import dependency_updates
lazy from hq.platform.application.deploy_outcomes import AWAITING, DEPLOYING, ENDED_STATES, outcome, standing
lazy from hq.platform.application.moments import moment, since_when, when
lazy from hq.platform.application.ui import counted

from .. import github_permissions
from ..permissions import GitHub
from .contract import Instant, ObservationRecord, ObservationSpec, ReadingPart, Stamp
from .firewall import FirewallList
from .git_repository import GitRepositoryRecord
from .github_access import RepositoryAccess
from .github_pulls import (
    FAILURES_KEPT,
    AlertCounts,
    AlertPart,
    CheckRun,
    JobFailure,
    PullRequestRecord,
    check_word,
    run_id_of,
)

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

# The app whose check suites are workflow runs, as GitHub names it.
ACTIONS = "github-actions"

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
ACCESS = ReadingPart("access", "Access and Actions policy", requires=(GitHub.ADMINISTRATION_READ,))
VARIABLES = ReadingPart("variables", "Actions variables", requires=(GitHub.VARIABLES_READ,))
# Who moved the default branch, each time.
MOVES = ReadingPart("moves", "Who moved the default branch", requires=(GitHub.CONTENTS_READ,))
# Each workflow's ``uses:`` lines and the commit each tag names now: what a
# pinning fix replaces them with.
WORKFLOW_PINS = ReadingPart("workflow_pins", "Workflow action pins", requires=(GitHub.CONTENTS_READ,))
# Of a repository opted in to updates: each app's Compose files, the open
# Dependency Dashboard, and the images each update moves.
COMPOSE = ReadingPart("compose", "Compose apps", requires=(GitHub.CONTENTS_READ, GitHub.ISSUES_READ))
# A failing job's step log, refused one job at a time while the checks read.
JOB_LOGS = ReadingPart("job_logs", "Failed job logs", requires=(GitHub.ACTIONS_READ,))
# Of each open pull request, what GitHub's GraphQL answers in one query per
# repository: its merge state, its review decision, every check on its head,
# commit statuses among them, and an update's files.
PULL_STATES = ReadingPart(
    "pull_states",
    "Merge, review and check states",
    requires=(
        GitHub.CONTENTS_READ,
        GitHub.PULL_REQUESTS_READ,
        GitHub.CHECKS_READ,
        GitHub.COMMIT_STATUSES_READ,
        GitHub.ACTIONS_READ,
    ),
)
PARTS = (
    CODE_SCANNING,
    DEPENDABOT,
    LEAKED_CREDENTIALS,
    BRANCH_RULES,
    ENVIRONMENTS,
    RUNNERS,
    ACCESS,
    VARIABLES,
    MOVES,
    WORKFLOW_PINS,
    COMPOSE,
    JOB_LOGS,
)
# The most Compose files a record keeps, which the controller reads from the
# record's schema in the bridge contract.
COMPOSE_KEPT = 500
# How many commits of a default branch HQ reads back, at most the 100 GitHub answers in a page.
HISTORY_KEPT = 100
# How many moves of a default branch HQ reads back, a page as well: past them it cannot say who made a
# commit its head.
MOVES_KEPT = 100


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
    # Its newest status: GitHub's state, when it was posted, what it says and
    # the log it links.
    state: str = ""
    state_at: Stamp = None
    description: str = ""
    url: str = ""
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
    def check_failed(self) -> bool:
        """Whether a check its deploy ran failed, as its declared outcome says."""

        return bool((outcome(self) or {}).get("check_failed"))

    @property
    def run_id(self) -> int:
        """The workflow run its log names, 0 for a log that names none."""

        return run_id_of(self.url)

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


class WaitingRun(TypedDict, total=False):
    """A run held for an operator's approval, and the environments it waits on."""

    id: int
    name: str
    sha: str
    url: str
    created_at: Instant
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
    # "development" for a package only building or testing uses, else
    # "runtime"; "" where GitHub does not say, which counts as runtime.
    scope: str
    # None where no version fixes it yet.
    first_patched_version: str | None
    url: str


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


class WorkflowPin(TypedDict, total=False):
    """One ``uses:`` line not pinned to a commit; ``sha`` is the commit its
    ref names, or "" where it could not be read."""

    path: str
    uses: str
    action: str
    ref: str
    sha: str


class WorkflowInput(TypedDict, total=False):
    """One value a workflow asks for as it is started, in its file's words:
    ``type`` as GitHub names it, and a default and each option as text."""

    name: str
    description: str
    type: str
    required: bool
    default: str
    options: list[str]


class WorkflowForm(TypedDict, total=False):
    """A workflow HQ offers as a form, one whose file's name ends ``.hq.yml``:
    ``form`` is that name before it, and its inputs stand as the file orders them."""

    form: str
    name: str
    inputs: list[WorkflowInput]


class ComposeImage(TypedDict, total=False):
    """One service's image in an app's Compose files, ``path`` its first.
    ``build`` is whether the service builds it on its host, where ``image`` is
    the name the build tags and no registry holds. ``health`` is the address
    its health is asked at, a scheme, a host and a port, "" where the files
    say none, and ``sign_in_client`` the client a sign-in proxy signs people
    in as, the one environment value read, "" where they do not say it."""

    path: str
    service: str
    image: str
    build: bool
    health: str
    sign_in_client: str


class MainCommit(TypedDict, total=False):
    """One commit of the default branch, and each app whose directory it changed."""

    sha: str
    subject: str
    parents: list[str]
    apps: list[str]


class BranchMove(TypedDict):
    """One time the default branch went from one commit to another, as GitHub's own record of its activity says it."""

    before: str
    after: str
    how: str
    """GitHub's word for it: ``pr_merge``, ``push``, ``force_push``."""
    account: str
    """GitHub's number for the account that made it, which never changes hands; blank where it names none."""
    login: str


class RepositoryRecord(GitRepositoryRecord):
    # GitHub's own number for it, the same under every name it has; 0 where none was read.
    id: int = 0
    private: bool = False
    # Read-only on GitHub: nothing more can land in it to protect.
    archived: bool = False
    pushed_at: Stamp = None
    # Every check on the head commit, as its last run stands, and why the failing ones failed, by name.
    check_runs: list[CheckRun] = []
    failures: dict[str, JobFailure] = Field(default={}, max_length=FAILURES_KEPT)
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
    rules: BranchRules | None = None
    environments: list[DeployEnvironment] = []
    runners: list[ActionsRunner] = []
    access: RepositoryAccess | None = None
    # Names only: a variable's value is never read.
    variables: list[str] | None = None
    # In the workflows and the local composite actions.
    pins: list[WorkflowPin] | None = None
    # Each ``uses:`` of a reusable workflow another repository holds, pinned or
    # not: what it uses in turn is not read here.
    called_workflows: list[str] | None = None
    # Each workflow a person may start from a form, read with the pins.
    forms: list[WorkflowForm] | None = None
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
    # Each server whose firewall is a list in it, read with the Compose part, as
    # ``caddy_folders`` is; None before that.
    firewalls: list[FirewallList] | None = None
    # Its newest commits, newest first, read with the Compose part.
    history: list[MainCommit] = Field(default=[], max_length=HISTORY_KEPT)
    # Each move of the default branch, newest first, asked after its head and at every read, so a move
    # GitHub lists late is there at the next; None where that was refused.
    moves: list[BranchMove] | None = Field(default=None, max_length=MOVES_KEPT)
    # What GitHub's change query answered when this record was read, hashed:
    # with when it was read in full (``read_at``), the plan HQ sends the controller.
    fingerprint: str = ""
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
    others_since: SkipJsonSchema[Stamp] = None


WEBHOOK_KIND = "github.webhook"
# The attempts a record holds: the delivery log's newest page, which the
# controller reads a hundred to a page (``github_webhook.go``).
DELIVERIES_READ = 100


class DeliveredExtension(ObservationRecord):
    """The commit of one extension production runs and the one main pins, and
    where its delivery stands: ``stage`` in words, ``stage_state`` as HQ reads it, None
    for one production already runs."""

    plugin: str
    running: str = ""
    pinned: str = ""
    stage: str = ""
    stage_state: str | None = None
    run_url: str = ""


class DeliveryRecord(ObservationRecord):
    """What production runs of each extension, against the commit main pins."""

    repository: str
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
    # What names the App as a person authorizes it, "" while its connection
    # holds no client secret, without which nobody can.
    client_id: str = ""
    events: list[str] = []
    # The delivery log's newest page, newest first as GitHub orders it.
    deliveries: list[Delivery] = Field(default=[], max_length=DELIVERIES_READ)


def app_settings(record: WebhookRecord) -> str:
    """The App's settings page on GitHub, where its events are ticked."""

    app, owner = record.app, record.owner
    if not app:
        return ""
    if record.organization and owner:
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


def _installed(record: InstallationRecord) -> str:
    """An installation as one line: "6 repositories · actions write, contents write"."""

    repositories = record.repositories
    shown = get_text_list([str(name).partition("/")[2] or str(name) for name in repositories], "and")
    granted = get_text_list([f"{name} {level}" for name, level in sorted((record.permissions).items())], "and")
    reach = (
        "All repositories" if record.selection == "all" else counted(len(repositories), "repository", "repositories")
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
    if then is not None and then == now:
        # The same sweep's, told again as it ends.
        return before.get("others_spent"), before.get("others_since")
    if then is None or now is None or then > now:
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


def with_standing_runs(last: Iterable[Mapping[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The runs reported, which are only what is news, and each run HQ held
    that is still a repository's latest or its latest that ended ``ok``."""

    named: set[tuple[str, bool]] = set()

    def stands(run: Mapping[str, Any]) -> bool:
        ways = (False, True) if run.get("outcome") == "ok" else (False,)
        said = {(str(name).lower(), ended) for name in run.get("repositories", ()) for ended in ways}
        new = not said <= named
        named.update(said)
        return new

    def started(run: Mapping[str, Any]) -> float:
        at = moment(run.get("started_at"))
        return at.timestamp() if at is not None else 0.0

    # Newest first, a report's own ahead of one HQ held as started with it.
    return [dict(run) for run in sorted((*records, *last), key=started, reverse=True) if stands(run)]


def _run_said(record: WorkflowRunRecord) -> str:
    """A run's conclusion once it has one, else its status, in its word."""

    said = str(record.conclusion or record.status or "")
    return check_word(said) if said else ""


def _allowance(record: AllowanceRecord) -> str:
    """The hour as one line: "4,210 of 5,000 left, resets 2:00 PM; HQ spent 12, others 30"."""

    resets = record.resets_at
    others = record.others_spent
    since = record.others_since if others is not None else None
    return say(
        t"{record.remaining:,} of {record.limit:,} left"
        t"{t', resets {when(resets)}' if resets is not None else ''}; HQ spent {record.spent:,}"
        t"{t', others {others:,}' if others is not None else ''}{t' {since_when(since)}' if since else ''}"
    )


OBSERVATIONS = (
    ObservationSpec(
        REPOSITORY_KIND,
        PROVIDER,
        "GitHub repository",
        RepositoryRecord,
        requires=(
            GitHub.METADATA_READ,
            GitHub.CONTENTS_READ,
            GitHub.CHECKS_READ,
            GitHub.PULL_REQUESTS_READ,
            GitHub.ACTIONS_READ,
            GitHub.DEPLOYMENTS_READ,
        ),
        parts=PARTS,
        title=lambda record: record.repository,
        relation="Built from repository",
        console=lambda record: record.url,
        from_last=carry_held,
    ),
    ObservationSpec(
        WORKFLOW_RUN_KIND,
        PROVIDER,
        "GitHub workflow run",
        WorkflowRunRecord,
        requires=(GitHub.METADATA_READ, GitHub.ACTIONS_READ, GitHub.CHECKS_READ),
        title=lambda record: f"{record.repository} {record.branch}: {record.name}",
        read_with=REPOSITORY_KIND,
        describe=_run_said,
        relation="Workflow run of",
        console=lambda record: record.url,
        at=lambda record: record.created_at,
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
            GitHub.ACTIONS_READ,
        ),
        parts=(PULL_STATES,),
        title=lambda record: f"{record.repository}#{record.number}",
        describe=lambda record: record.title,
        read_with=REPOSITORY_KIND,
        relation="Open pull request of",
        console=lambda record: record.url,
        from_last=carry_held,
    ),
    ObservationSpec(
        PROFILE_KIND,
        PUBLIC_PROVIDER,
        "GitHub profile",
        ProfileRecord,
        parts=(AVATAR,),
        title=lambda record: record.login,
        relation="Public profile of",
        console=lambda record: record.url,
        every=_PROFILE_EVERY,
        credential="none",
        # An account is connected through the App.
        tool=PROVIDER,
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
        title=lambda record: record.owner,
        describe=lambda record: (
            f"{counted(len(record.repositories), 'repository', 'repositories')}"
            f" · {dependency_updates.seen(record.outcome).label}"
        ),
        relation="Dependency updates of",
        at=lambda record: record.finished_at or record.started_at,
        every=_DEPENDENCY_RUN_EVERY,
        from_last=with_standing_runs,
    ),
    ObservationSpec(
        ALLOWANCE_KIND,
        PROVIDER,
        "GitHub hourly allowance",
        AllowanceRecord,
        # GitHub's rate limit answer is free.
        asks_no_scope=True,
        title=lambda record: str(record.account or record.installation),
        describe=_allowance,
        relation="Hourly allowance of",
        from_last=with_others_spent,
    ),
    ObservationSpec(
        WEBHOOK_KIND,
        PROVIDER,
        "GitHub App webhook",
        WebhookRecord,
        # Two calls a sweep, each the App's own, signed with its key, so they
        # spend no installation's allowance.
        asks_no_scope=True,
        title=lambda record: record.app,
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
        title=lambda record: record.account,
        describe=_installed,
        relation="Installation of",
        console=lambda record: record.url,
    ),
)
