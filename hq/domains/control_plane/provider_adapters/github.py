"""GitHub as HQ declares it: continuous delivery and the pull requests it merges.

Delivery: the controller (controller/providers/github_delivery.go) compares
the running image's lock with the commit of the extensions its repository's
main pins, and reports each stage on that commit; HQ starts nothing. A pull request is merged at the
head commit a person approved (controller/providers/github_merge.go).
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict, get_args

from django.utils.text import get_text_list
from pydantic import Field

from hq.platform.application.command_fields import Choices
from hq.platform.application.deploy_outcomes import ENDED_STATES, PRODUCTION, state_said
from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import MESSAGE
from hq.platform.application.labels import capfirst, prose, short_commit
from hq.platform.application.records.fields import RecordId
from hq.platform.application.ui import ended
lazy from hq.platform.application.automation_sources import scan_pushed
lazy from hq.platform.application.dependency_updates import ring_pushed
lazy from hq.platform.application.deploy_flow import deploys_from
lazy from hq.platform.application.linked_accounts import access_revoked

from ..compose_keys import WRITTEN, RemovedKey
from ..connection_shapes import GITHUB_APP
from ..credential_spec import Granted, Grants
from ..inbound_spec import EventFact, InboundSpec, SignatureScheme, Text
from ..observations import firewall, github as readings
from ..observations.firewall import FirewallEntry
from ..observations.github import PROVIDER
from ..observations.github_pulls import FAILING_CONCLUSIONS
from ..observations.host import REHEARSAL_KIND
from ..permissions import GitHub, Permission
from ..provider_spec import (
    ConnectionKind,
    ForSection,
    ProviderModel,
    ProviderSpec,
    ReadoutRow,
    SharedValue,
    applies,
    locked,
)
from ..works_with import WorksWith
from .contracts import GitMerge, Landed
from .github_account import ACCOUNT_KIND, GitHubAccountSpec, GitHubAsApp, account_key

KIND = "github.delivery"
# Shared values (``SHARED``): the controller reports a sweep's record with the
# same defaults, which is what lets `adopts` recognize it.
type GitHubDeliveryProduction = Literal["Every extension at the commit main pins, confirmed on GitHub"]
(CURRENT,) = get_args(GitHubDeliveryProduction.__value__)
MAIN_BRANCH = "main"
# A repository as owner/name, and a commit by its whole sha, as GitHub names each.
REPOSITORY = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
COMMIT = r"^[0-9a-f]{40}$"


def _from_record(record: readings.DeliveryRecord) -> dict[str, Any]:
    return {
        "repository": record.repository,
        "branch": record.branch,
        "production": record.production,
    }


def _plugin_state(item: Mapping[str, Any]) -> str:
    """One plugin's line: what runs, and what stands between it and the latest."""

    running, pinned = short_commit(item.get("running")), short_commit(item.get("pinned"))
    if not pinned or pinned == running:
        return f"Live at {running}" if running else "Live"
    stage = str(item.get("stage", "")).strip()
    return prose(ended(f"Runs {running}, main pins {pinned}"), ended(stage))


def _readout(_spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    return tuple(
        ReadoutRow(str(item.get("plugin", "")), "", _plugin_state(item))
        for item in status.get("extensions") or ()
        if isinstance(item, Mapping)
    )


def _console(record: dict[str, Any]) -> str:
    """The run a plugin is waiting on, else the repository's runs."""

    for item in record.get("extensions") or ():
        if isinstance(item, Mapping) and item.get("run_url"):
            return str(item["run_url"])
    repository = str(record.get("repository", ""))
    return f"https://github.com/{repository}/actions" if repository else ""


class GitHubDeliverySpec(ProviderModel):
    """The repository that deploys HQ, which HQ checks production against."""

    repository: Annotated[str, Describe(api="The repository whose deploy workflow deploys HQ.")] = Field(
        pattern=REPOSITORY,
        title="Repository",
    )
    branch: Annotated[str, Describe(api="The branch HQ is deployed from.")] = Field(
        default=MAIN_BRANCH, pattern=r"^[A-Za-z0-9_./-]+$", title="Branch"
    )
    production: Annotated[GitHubDeliveryProduction, Describe(api="What production must match.")] = Field(
        default=CURRENT, title="Production"
    )


DEFINITION = ProviderSpec(
    KIND,
    "Checks that production runs the extension versions HQ's main branch pins.",
    GitHubDeliverySpec,
    actions={"reconcile": applies(automatic=True)},
    reports={"reconcile": readings.DeliveryRecord},
    label="HQ deploys",
    label_plural="HQ deploys",
    name=lambda _spec: "HQ deploys",
    reported_fields=("production",),
    # Each plugin's commits and stage, which the readout and a delivery's progress read.
    observed_fields=("extensions",),
    console=_console,
    console_label="Open deploy on GitHub",
    connection_providers=(PROVIDER,),
    _from_record=_from_record,
    identity=lambda spec: (spec["repository"],),
    key_hint=lambda _record: "delivery",
    adopts=lambda record: record.production == CURRENT,
    record=readings.DeliveryRecord,
    readout=_readout,
    advanced_fields=("branch", "production"),
    declaration_only=True,
    removal_note=lambda spec: f"Approvals still start the deploy in {ended(spec.get('repository', 'the repository'))}",
)


PULL_REQUEST_KIND = "github.pull_request"
# A repository a declaration names.
type Repository = Annotated[
    str, Describe(api="The repository, as owner/name."), Field(pattern=REPOSITORY, title="Repository")
]
# The action that merges one, ``OperationRequest.Action.MERGE``.
MERGE = "merge"
# Why GitHub would not merge one: the head moved after the approval (409),
# GitHub refused it as it stands (405), its head's checks fail or have not all
# passed yet, HQ's update plan does not name its repository, the App is not
# installed there, or it is open from a fork or against a branch other than
# the repository's default.
type GitHubMergeRefusal = Literal[
    "head_moved",
    "not_mergeable",
    "checks_failing",
    "checks_pending",
    "not_planned",
    "not_installed",
    "from_fork",
    "not_default_branch",
]


class GitHubPullRequestSpec(ProviderModel):
    """One pull request, at the head commit a person approved merging."""

    repository: Repository
    number: Annotated[RecordId, Describe(api="The pull request's number.")] = Field(title="Number")
    head_sha: Annotated[str, Describe(api="The head commit approved; GitHub refuses the merge once it moves.")] = Field(
        pattern=COMMIT, title="Head commit"
    )


@MESSAGE
class MergeInput(Landed):
    """What a claimed merge says of itself in the commit it makes, under GitHub's own title."""


class GitHubMergeStatus(ProviderModel):
    """What a merge reports: the commit it made and the one it was made onto,
    "" where GitHub did not say, or why GitHub refused it."""

    merge_sha: str = ""
    onto: str = ""
    refused: GitHubMergeRefusal | None = None


PULL_REQUEST = ProviderSpec(
    PULL_REQUEST_KIND,
    "A pull request HQ merges, at the head commit you approved.",
    GitHubPullRequestSpec,
    actions={
        "reconcile": locked("Nothing to apply. Merge it from its update."),
        MERGE: applies(),
    },
    reports={MERGE: GitHubMergeStatus},
    label="Pull request",
    name=lambda spec: f"{spec.get('repository', '')}#{spec.get('number', '')}",
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["repository"]), str(spec["number"])),
    key_hint=lambda spec: f"{spec.get('repository', '')}-{spec.get('number', '')}".replace("/", "-"),
    console=lambda spec: f"https://github.com/{spec.get('repository', '')}/pull/{spec.get('number', '')}",
    console_label="Open pull request on GitHub",
    declaration_only=True,
    ends_with=MERGE,
    lands="hq.platform.application.app_update_approval:landing",
)
# The branches HQ's pull requests of an app's Compose files are opened from:
# Renovate's image updates, and HQ's own proposals of a hardening change.
PullBranch = Literal["renovate/", "hq/harden/"]
UPDATE_BRANCH: str
PROPOSAL_BRANCH: str
UPDATE_BRANCH, PROPOSAL_BRANCH = get_args(PullBranch)
PROPOSAL_KIND = "github.proposal"
# The action that opens one, ``OperationRequest.Action.PROPOSE``.
PROPOSE = "propose"
# A Compose file of one app, as the repositories HQ reads lay them out
# (``github_compose.go``, composeApp).
COMPOSE_FILE = r"^compose/[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+\.ya?ml$"
# Why GitHub or the controller would not open one: the repository is not one
# HQ's update plan names, the App is not installed there, the file does not
# hold the service, or the edit would leave the file as it is.
type GitHubProposalRefusal = Literal["not_planned", "not_installed", "no_service", "unchanged"]


class GitHubProposalSpec(ProviderModel):
    """One edit of one service in one app's Compose file, proposed as a pull
    request from a branch of HQ's own: one per branch, so asking again
    answers the pull request already open."""

    repository: Repository
    path: Annotated[str, Describe(api="The Compose file it edits, from the repository's root.")] = Field(
        pattern=COMPOSE_FILE, max_length=200, title="Compose file"
    )
    branch: Annotated[
        str, Describe(api="The branch it is proposed from, under HQ's own prefix; never the default branch.")
    ] = Field(pattern=rf"^{PROPOSAL_BRANCH}[a-z0-9][a-z0-9._-]*$", max_length=120, title="Branch")
    service: Annotated[str, Describe(api="The service of the file it edits.")] = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=100, title="Service"
    )
    set: Annotated[
        str, Describe(api="The keys it sets under the service, as a YAML mapping; each replaces its key.")
    ] = Field(default="", max_length=4000, pattern=WRITTEN, title="Keys set")
    remove: Annotated[list[RemovedKey], Describe(api="The keys it removes from the service.")] = Field(
        default_factory=list, max_length=20, title="Keys removed"
    )
    read_only: Annotated[
        list[str], Describe(api="The mounts of the service it makes read-only, each by its path in the container.")
    ] = Field(default_factory=list, max_length=50, title="Mounts made read-only")
    title: Annotated[str, Describe(api="The pull request's title, and its commit's message.")] = Field(
        min_length=1, max_length=200, title="Title"
    )
    body: Annotated[str, Describe(api="What the change can break, which its pull request says too.")] = Field(
        default="", max_length=4000, title="Description"
    )


@MESSAGE
class ProposeInput(Landed):
    """What a claimed proposal says of itself; what it changes is its record's spec."""


class GitHubProposalStatus(ProviderModel):
    """What a proposal reports: the pull request it opened or found open, or why none."""

    number: int = 0
    head_sha: str = ""
    # The commit it made on its branch, "" where it answered a pull request
    # already open: the one head HQ merges as its own.
    committed: str = ""
    url: str = ""
    refused: GitHubProposalRefusal | None = None


PROPOSAL = ProviderSpec(
    PROPOSAL_KIND,
    "A change to one app's Compose file HQ proposes as a pull request, for you to approve.",
    GitHubProposalSpec,
    actions={
        "reconcile": locked("Nothing to apply. Propose it from its finding."),
        PROPOSE: applies(),
    },
    reports={PROPOSE: GitHubProposalStatus},
    label="Proposed change",
    name=lambda spec: str(spec.get("title", "")),
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["repository"]), str(spec["branch"])),
    key_hint=lambda spec: f"{spec.get('repository', '')}-{spec.get('branch', '')}".replace("/", "-"),
    console=lambda spec: f"https://github.com/{spec.get('repository', '')}/pulls",
    console_label="Open pull requests on GitHub",
    declaration_only=True,
    ends_with=PROPOSE,
    lands="hq.platform.application.app_update_open:landing",
)


WORKFLOW_KIND = "github.workflow"
# The action that has one write its change, ``OperationRequest.Action.WRITE``.
WRITE = "write"
# The branches a workflow HQ starts writes its change on, one for each time it is started.
WRITTEN_BRANCH = "hq/apps/"
# What a workflow offered as a form is called: its file's name before ``.hq.yml``.
FORM = r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$"


class GitHubWorkflowSpec(ProviderModel):
    """One start of a workflow the repository offers as a form, on a branch
    of HQ's own that its one commit is taken from."""

    repository: Repository
    form: Annotated[str, Describe(api="The workflow, by its file's name before `.hq.yml`.")] = Field(
        pattern=FORM, max_length=100, title="Form"
    )
    branch: Annotated[str, Describe(api="The branch it writes its change on, made for this start alone.")] = Field(
        pattern=rf"^{WRITTEN_BRANCH}[A-Za-z0-9_][A-Za-z0-9_.-]*$", max_length=160, title="Branch"
    )
    title: Annotated[str, Describe(api="The pull request's title.")] = Field(
        min_length=1, max_length=200, title="Title"
    )


@MESSAGE
class WriteInput(Landed):
    """What a claimed write has the workflow do: start with the values, or, once its run passed, propose what that wrote."""

    values: dict[str, str]
    """Each input's value, by its name, as text."""
    run: int
    """The run whose commit to propose; 0 to start one."""
    drops: str
    """The branch of the try this start takes the place of, deleted first; "" for none."""


class GitHubWorkflowStatus(ProviderModel):
    """What a write reports: the run it started, then the pull request it
    opened of that run's one commit and how many files it changes."""

    run: int = 0
    run_url: str = ""
    number: int = 0
    committed: str = ""
    url: str = ""
    files: int = 0


WORKFLOW = ProviderSpec(
    WORKFLOW_KIND,
    "A change a workflow of a repository writes, which HQ proposes as a pull request.",
    GitHubWorkflowSpec,
    actions={"reconcile": locked("Nothing to apply. Start it from its form."), WRITE: applies()},
    reports={WRITE: GitHubWorkflowStatus},
    label="Form",
    name=lambda spec: str(spec.get("title", "")),
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["repository"]), str(spec["branch"])),
    key_hint=lambda spec: f"{spec.get('repository', '')}-{spec.get('branch', '')}".replace("/", "-"),
    declaration_only=True,
    ends_with=WRITE,
    lands="hq.platform.application.repository_forms:landing",
)


FIREWALL_PATH_KIND = "github.firewall_path"
# The action that changes one, ``OperationRequest.Action.SAVE``.
SAVE = "save"


class GitHubFirewallPathSpec(ProviderModel):
    """One path of one server's firewall, in the list its repository keeps."""

    repository: Repository
    server: Annotated[str, Describe(api="The machine whose list holds it, by its name in HQ.")] = Field(
        pattern=r"^[a-z0-9-]+$", max_length=100, title="Machine"
    )
    name: Annotated[str, Describe(api="What the list calls the path, for good.")] = Field(
        pattern=firewall.NAME, max_length=firewall.NAME_KEPT, title="Path"
    )


@MESSAGE
class SaveAsked(TypedDict):
    """What a save of a server's firewall path changes in git, as it was asked for."""

    was: FirewallEntry | None
    """The path as whoever asked saw it, each port it opened said; git holding another refuses it. Null for a new one."""
    now: FirewallEntry | None
    """The path as git is to hold it; null takes it out."""


@MESSAGE
class SaveInput(SaveAsked, Landed):
    """What a claimed save of a server's firewall path changes in git, as it was asked for."""


class GitHubFirewallPathStatus(ProviderModel):
    """What a save reports: the merge that made the change, null where git held it so already, and the commit that then held it."""

    merged: GitMerge | None = None
    commit: str = ""


FIREWALL_PATH = ProviderSpec(
    FIREWALL_PATH_KIND,
    "One allowed path in a server's firewall, kept in its git repository.",
    GitHubFirewallPathSpec,
    actions={"reconcile": locked("Nothing to apply. Change it from its machine."), SAVE: applies()},
    reports={SAVE: GitHubFirewallPathStatus},
    label="Firewall path",
    name=lambda spec: f"{spec.get('name', '')} on {spec.get('server', '')}",
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["repository"]), str(spec["server"]), str(spec["name"])),
    key_hint=lambda spec: f"{spec.get('server', '')}-{spec.get('name', '')}",
    declaration_only=True,
    ends_with=SAVE,
    lands="hq.platform.application.firewall_change:landing",
)
DEPLOYMENT_KIND = "github.deployment"
# What HQ asks a deployment to say of its apply: under way while the run
# runs, then how it ended, in GitHub's words for a deployment's state.
_DeploymentState = Literal["in_progress", "success", "failure"]
type GitHubDeploymentState = Annotated[
    _DeploymentState, Choices((state, state_said(state)[0]) for state in get_args(_DeploymentState))
]


def deployments_page(repository: str, environment: str) -> str:
    """GitHub's page of the deployments to ``environment`` of ``repository``."""

    return f"https://github.com/{repository}/deployments/{environment}"


class GitHubDeploymentSpec(ProviderModel):
    """The newest apply of a repository's commit on one machine, as a GitHub
    deployment to the environment named for the machine: one deployment per
    run, named by its payload, so asking again reuses it."""

    repository: Repository
    environment: Annotated[str, Describe(api="The environment, named for the machine the apply runs on.")] = Field(
        pattern=r"^[A-Za-z0-9_.-]+$", max_length=255, title="Environment"
    )
    sha: Annotated[str, Describe(api="The commit the apply runs.")] = Field(pattern=COMMIT, title="Commit")
    run: Annotated[str, Describe(api="The apply's run, by its ID, which its deployment's payload names.")] = Field(
        pattern=r"^[0-9a-f-]{36}$", title="Run"
    )
    state: Annotated[GitHubDeploymentState, Describe(api="The state its newest status is to say.")] = Field(
        title="Deployment status"
    )
    log_url: Annotated[str, Describe(api="The run's page, which its status links as the log.")] = Field(
        pattern=r"^https://", max_length=2000, title="Run page"
    )


DEPLOYMENT = ProviderSpec(
    DEPLOYMENT_KIND,
    "Reports an app update on one machine as a GitHub deployment.",
    GitHubDeploymentSpec,
    # Automatic, so a state written while its last ask was under way is asked again.
    actions={"reconcile": applies(automatic=True)},
    reports={"reconcile": None},
    label="GitHub deployment",
    name=lambda spec: f"{spec.get('repository', '')} to {spec.get('environment', '')}",
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["repository"]), str(spec["environment"])),
    key_hint=lambda spec: f"{spec.get('repository', '')}-{spec.get('environment', '')}".replace("/", "-"),
    console=lambda spec: deployments_page(str(spec.get("repository", "")), str(spec.get("environment", ""))),
    console_label="Open deployments on GitHub",
    declaration_only=True,
    # Applying an app update writes it.
    created_from="updates",
    stands_in=(readings.REPOSITORY_KIND, "repository"),
)
ACCOUNT = ProviderSpec(
    ACCOUNT_KIND,
    "Your own GitHub account, connected to HQ through its GitHub App.",
    GitHubAccountSpec,
    actions={"reconcile": applies()},
    reports={"reconcile": None},
    label="GitHub account",
    name=lambda _spec: "GitHub account",
    connection_providers=(PROVIDER,),
    identity=lambda spec: (str(spec["person"]),),
    key_hint=lambda spec: account_key(spec["person"]),
    declaration_only=True,
    ends_with="reconcile",
    # Only its person's own command writes one (``github_account``).
    withheld=True,
)
DEFINITIONS = (DEFINITION, PULL_REQUEST, PROPOSAL, WORKFLOW, DEPLOYMENT, FIREWALL_PATH, ACCOUNT)
OBSERVATIONS = readings.OBSERVATIONS

SHARED = (
    SharedValue(
        "FirewallNameShape",
        Annotated[str, Field(pattern=firewall.NAME, max_length=firewall.NAME_KEPT)],
        "What a server's firewall list calls a path or an end of one.",
    ),
    SharedValue(
        "FirewallReason",
        Annotated[str, Field(pattern=firewall.REASON, max_length=firewall.REASON_KEPT)],
        "Why a path is open, in one sentence a person reads.",
    ),
    SharedValue(
        "GitHubDeliveryProduction",
        (CURRENT,),
        "What a github.delivery record says of production once it runs the commit "
        "main pins. Until then it says what stands between.",
        varnames=("GitHubDeliveryProductionCurrent",),
    ),
    SharedValue(
        "GitHubMergeRefusal",
        get_args(GitHubMergeRefusal.__value__),
        "Why GitHub refused a merge, as a refused merge's status says it.",
    ),
    SharedValue(
        "GitHubAsApp",
        get_args(GitHubAsApp.__value__),
        "Why a change a person asked for or approved is made on GitHub as HQ's App.",
    ),
    SharedValue(
        "GitHubPullBranch",
        get_args(PullBranch),
        "The prefix of a branch HQ's app pull requests are opened from: Renovate's updates, and HQ's proposals.",
        varnames=("GitHubPullBranchUpdate", "GitHubPullBranchProposal"),
    ),
    SharedValue(
        "GitHubWorkflowBranch",
        (WRITTEN_BRANCH,),
        "The prefix of a branch a workflow HQ starts writes its change on.",
        varnames=("GitHubWorkflowBranchWritten",),
    ),
    SharedValue(
        "GitHubProposalRefusal",
        get_args(GitHubProposalRefusal.__value__),
        "Why a proposal opened no pull request, as its status says it.",
    ),
    SharedValue(
        "GitHubDeploymentState",
        get_args(_DeploymentState),
        "The state HQ asks a github.deployment's newest status to say.",
    ),
    SharedValue(
        "GitHubFailingConclusion",
        tuple(sorted(FAILING_CONCLUSIONS)),
        "A conclusion that fails a check, a job or a run, as GitHub words it.",
    ),
)

# GitHub's access levels, least first: each grants what the ones before it do.
_LEVELS = ("read", "write", "admin")


def _gives(granted: Mapping[str, str], permission: Permission) -> bool:
    key, _, level = permission.api.partition(": ")
    return _LEVELS.index(level) <= (_LEVELS.index(granted[key]) if granted.get(key) in _LEVELS else -1)


def granting(permissions: Iterable[Permission]) -> dict[str, str]:
    """The permissions an installation states, as ``GET /app/installations``
    does, that give each of ``permissions`` and nothing more."""

    found: dict[str, str] = {}
    for permission in permissions:
        if not _gives(found, permission):
            key, _, level = permission.api.partition(": ")
            found[key] = level
    return found


def _short(record: readings.InstallationRecord, asked: tuple[Permission, ...]) -> tuple[Permission, ...]:
    return tuple(permission for permission in asked if not _gives(record.permissions, permission))


def _surplus(_record: readings.InstallationRecord, _asked: tuple[Permission, ...]) -> tuple[str, ...]:
    """None: an installation grants no more than the App's registration,
    which ``deploy/github-apps.json`` holds to what HQ's controller and its
    pipeline ask of the one App, so its writes beyond this connection's are
    the pipeline's."""

    return ()


def _grant(
    records: tuple[readings.InstallationRecord, ...],
    apps: tuple[readings.WebhookRecord, ...],
    missing: tuple[Permission, ...],
    _unused: tuple[str, ...],
) -> Granted:
    """GitHub's step for ``missing``, and the pages it is taken on: an
    installation grants only what the App's registration holds, so one that
    is granted somewhere waits only on the others' owners accepting it in
    their installation's settings ("Approving updated permissions for a
    GitHub App"), and one granted nowhere is first added to the App's
    permissions in its settings ("Modifying a GitHub App registration")."""

    short = [record for record in records if _short(record, missing)]
    accounts = get_text_list(sorted(record.account for record in short), "and")
    accept = f"accept the App's new permissions in its installation's settings on {accounts}"
    behind = [name for name in missing if not any(_gives(record.permissions, name) for record in records)]
    settings = (
        tuple(("Open the App's settings", url) for app in apps if (url := readings.app_settings(app))) if behind else ()
    )
    if behind:
        accept = f"Give the App {get_text_list([str(name) for name in behind], 'and')} under Permissions and events in its settings, then {accept}"
    installations = tuple(
        (
            f"Open the installation on {record.account}" if len(short) > 1 else "Open the installation's settings",
            record.url,
        )
        for record in short
        if record.url
    )
    return Granted(ended(capfirst(accept)), (*settings, *installations))


# The connection this provider's credential arrives through, beside its kinds:
# admitting the module admits both.
CONNECTIONS = {
    # An app's permissions are fine-grained and each token HQ mints is
    # narrowed again to one call's repositories and permissions.
    PROVIDER: ConnectionKind(
        "GitHub App",
        "scoped",
        GITHUB_APP,
        create=(
            "A GitHub App installed on your account. Its settings page gives its App ID and a private key to download."
        ),
        create_url="https://github.com/settings/apps/new",
        # What the controller's own tokens write with: a deployment an apply
        # makes and its statuses, an extension's admission check run, a
        # comment on a pull request, a workflow's start, and a merge (its contents and the pull request).
        writes=(
            GitHub.ACTIONS_WRITE,
            GitHub.CHECKS_WRITE,
            GitHub.CONTENTS_WRITE,
            GitHub.DEPLOYMENTS_WRITE,
            GitHub.PULL_REQUESTS_WRITE,
        ),
        gives="HQ's deploys that need your approval.",
        # What an account starred is read under the App's allowance, with no permission of it.
        sections={"Projects": ForSection(gives="repo rules on your repositories", kinds=(readings.PROFILE_KIND,))},
        grants=Grants(readings.InstallationRecord, _short, _surplus, _grant, registration=readings.WebhookRecord),
    ),
}

# What one App webhook sends from every installation, each event making its
# repository's full read due, and the webhook's own, since a delivery that
# arrived is one GitHub's log no longer counts as failing; GitHub's docs name
# the permission each needs
# (https://docs.github.com/en/webhooks/webhook-events-and-payloads). A
# deployment review is requested the moment a run starts waiting on a reviewer;
# a merge group, as a pull request joins or leaves a merge queue. An event
# with a fact draws what its body says as told until its subject's next read
# (``github_estate.Repository``), and asks for that read only where its body cannot carry
# what a page shows. A suite is taken only as it completes: requested, it may
# be an app's that never runs a check.
_REPOSITORY_EVENTS = {
    "push": "Push",
    "check_suite.completed": "Check suite completed",
    "pull_request": "Pull request",
    "deployment_status": "Deployment status",
    "deployment_review": "Deployment review",
    "merge_group": "Merge queue",
    "dependabot_alert": "Dependabot alert",
    readings.CODE_SCANNING_ALERT_EVENT: "Code scanning alert",
    "secret_scanning_alert": "Secret scanning alert",
    "workflow_run": "Workflow run",
}
# What GitHub sends every App, with nothing to tick and no way to
# (docs.github.com, webhook events and payloads): a permission accepted or a
# repository added changes what the App can read of each repository.
UNTICKED = {"installation": "Installation", "installation_repositories": "Installation repositories"}
# One it sends the same way: a person took back what lets the App act as them.
AUTHORIZATION = "github_app_authorization"
# What each event asks a read for: what its body cannot carry and HQ uses. Its
# pointers and values are GitHub's schema of its payload (docs.github.com,
# webhook events and payloads).

# The actions that change what only a read of a pull request holds: its head's
# checks, files and alerts, whether it can merge, or its review.
_PULL_READ_ON = frozenset(
    {"opened", "reopened", "synchronize", "review_requested", "review_request_removed", "enqueued", "dequeued"}
)
# The events whose runs on the default branch are always the branch's own.
_BRANCH_EVENTS = frozenset({"push", "schedule"})


def _pull_asks(said: Mapping[str, str]) -> bool:
    """One whose action moves what only a read holds, or whose base branch was
    changed: an edit of its title or its text is told whole."""

    return said["action"] in _PULL_READ_ON or bool(said["base_was"])


def _run_asks(said: Mapping[str, str]) -> bool:
    """One that ended, for why it failed, whether its pull request can merge
    now, or whether a dispatched one checked the commit it ran at. One that
    passed for the default branch is told whole: its jobs, and a tag or a
    deployment it made, have events of their own."""

    passed = said["conclusion"] == "success" and said["event"] in _BRANCH_EVENTS
    return said["status"] == "completed" and not (passed and said["branch"] == said["default_branch"])


def _push_asks(said: Mapping[str, str]) -> bool:
    """One that moved a branch, for the default branch's files and checks and
    whether each pull request into it can still merge, or a tag, for its
    release. A branch other than the default one that was made or deleted
    holds nothing HQ reads until a pull request, which has events of its own."""

    head = said["ref"].removeprefix("refs/heads/")
    other = head not in (said["ref"], said["default_branch"])
    return not (other and "true" in (said["created"], said["deleted"]))


def _revoked(_subject: str, account_id: str, _said: Mapping[str, str], at: datetime) -> None:
    access_revoked(account_id, at)


def _pushed(repository: str, commit: str, said: Mapping[str, str], _at: datetime) -> None:
    """A push that moved the default branch may hold what Renovate offers, or playbooks to scan."""

    if said.get("ref") == f"refs/heads/{said.get('default_branch')}":
        ring_pushed(repository, commit)
        scan_pushed(repository, commit)


def _moves_deploy(event: str, repository: str, said: Mapping[str, str]) -> bool:
    """Whether an event moves how far HQ's deploy is, which the controller
    reads from the pin on its repository's default branch and, while that is
    not live, from Deploy's runs there (``github_delivery.go``): a push to that
    branch, a run on it, or a review its deploy waits on."""

    branch = said.get("default_branch", "")
    if event == "push":
        return said.get("ref") == f"refs/heads/{branch}" and deploys_from(repository)
    on_it = not said or (said.get("branch") == branch and said.get("event") != "pull_request")
    return on_it and deploys_from(repository, under_way=True)


def _may_rehearse(_event: str, repository: str, said: Mapping[str, str]) -> bool:
    """Whether a job may be the rehearsal of HQ's next release: one that ended on the branch HQ deploys from."""

    ended = said.get("status") == "completed" and said.get("branch") == said.get("default_branch", "")
    return ended and deploys_from(repository)


# A pull request as GitHub's webhook payload carries it
# (docs.github.com, webhook events and payloads, pull_request).
_PULL_REQUEST = {
    "number": 12,
    "html_url": "https://github.com/example/app/pull/12",
    "title": "Add the example feature",
    "user": {"login": "example"},
    "draft": False,
    "state": "open",
    "merged_at": None,
    "head": {
        "sha": "fedcba9876543210fedcba9876543210fedcba98",
        "ref": "example-feature",
        "repo": {"full_name": "example/app"},
    },
    "base": {"sha": "0123456789abcdef0123456789abcdef01234567", "ref": "main"},
    "created_at": "2026-01-15T12:00:00Z",
    "updated_at": "2026-01-15T12:05:00Z",
}
# A workflow run as GitHub's webhook payload carries it
# (docs.github.com, webhook events and payloads, workflow_run).
_WORKFLOW_RUN = {
    "id": 7,
    "name": "CI",
    "head_branch": "main",
    "head_sha": "76543210fedcba9876543210fedcba9876543210",
    "event": "push",
    "status": "in_progress",
    "conclusion": None,
    "html_url": "https://github.com/example/app/actions/runs/7",
    "created_at": "2026-01-15T12:01:30Z",
    "updated_at": "2026-01-15T12:02:00Z",
}
# Each reading an event is told of, by its kind.
_READ = {each.kind: each for each in readings.OBSERVATIONS}
INBOUND = {
    PROVIDER: InboundSpec(
        {
            **dict.fromkeys(_REPOSITORY_EVENTS, (*readings.REPOSITORY_KINDS, readings.WEBHOOK_KIND)),
            **dict.fromkeys(
                ("push", "workflow_run", "deployment_review"),
                (*readings.REPOSITORY_KINDS, readings.WEBHOOK_KIND, KIND),
            ),
            "workflow_job": (*readings.REPOSITORY_KINDS, REHEARSAL_KIND),
            **dict.fromkeys(UNTICKED, (readings.INSTALLATION_KIND, *readings.REPOSITORY_KINDS, readings.WEBHOOK_KIND)),
            AUTHORIZATION: (readings.WEBHOOK_KIND,),
        },
        named={
            **_REPOSITORY_EVENTS,
            "workflow_job": "Workflow job",
            **UNTICKED,
            AUTHORIZATION: "Access to a GitHub account",
        },
        starts={"push": _pushed, AUTHORIZATION: _revoked},
        where={KIND: _moves_deploy, REHEARSAL_KIND: _may_rehearse},
        path="/github",
        # "sha256=<hex>" over the body alone (docs.github.com, validating
        # webhook deliveries).
        scheme=SignatureScheme("X-Hub-Signature-256", "sha256"),
        delivery_header="X-GitHub-Delivery",
        event_header="X-GitHub-Event",
        action_pointer="/action",
        subject_pointer="/repository/full_name",
        secret_binding="GITHUB_WEBHOOK_SECRET",  # noqa: S106 - the Worker secret's name, never its value
        # "Payloads are capped at 25 MB" (docs.github.com, webhook events and payloads).
        max_body_bytes=25 * 1024 * 1024,
        # The delivery log is not: a delivery that failed never arrives.
        complete=readings.REPOSITORY_KINDS,
        requires=(
            GitHub.CONTENTS_READ,
            GitHub.ACTIONS_READ,
            GitHub.CHECKS_READ,
            GitHub.PULL_REQUESTS_READ,
            GitHub.DEPLOYMENTS_READ,
            GitHub.MERGE_QUEUES_READ,
            GitHub.DEPENDABOT_ALERTS_READ,
            GitHub.CODE_SCANNING_ALERTS_READ,
            GitHub.SECRET_SCANNING_ALERTS_READ,
        ),
        facts={
            # Its one action is "revoked", its sender whose access it was, and
            # it gives no time (docs.github.com, webhook events and payloads,
            # github_app_authorization).
            AUTHORIZATION: EventFact(
                _READ[readings.WEBHOOK_KIND],
                "",
                {},
                beside={"login": "/sender/login"},
                about="/sender/id",
                said_at=(),
                example={"action": "revoked", "sender": {"login": "example", "id": 583231, "type": "User"}},
            ),
            # An alert's change, as GitHub's webhook payload says it
            # (docs.github.com, webhook events and payloads,
            # code_scanning_alert): its ref names the pull request whose merge
            # it was found on, so a read takes that pull request's alerts
            # afresh; a person's dismissal or reopening sends an empty ref, and
            # the alert stands on every ref, so a read takes them all.
            readings.CODE_SCANNING_ALERT_EVENT: EventFact(
                _READ[readings.PULL_REQUEST_KIND],
                "",
                {},
                beside={"ref": "/ref"},
                about="/ref",
                said_at=("/alert/dismissed_at", "/alert/fixed_at", "/alert/created_at"),
                asks_when=lambda _said: True,
                example={
                    "action": "fixed",
                    "alert": {
                        "number": 10,
                        "created_at": "2026-01-15T12:00:00Z",
                        "html_url": "https://github.com/example/app/security/code-scanning/10",
                        "state": "fixed",
                        "dismissed_at": None,
                        "rule": {"id": "py/sql-injection", "severity": "error", "description": "SQL injection"},
                        "most_recent_instance": {"ref": "refs/pull/11/merge", "state": "fixed"},
                    },
                    "ref": "refs/pull/11/merge",
                    "commit_oid": "0123456789abcdef0123456789abcdef01234567",
                    "repository": {"full_name": "example/app"},
                },
            ),
            # A deployment's new status, as GitHub's webhook payload says it
            # (docs.github.com, webhook events and payloads,
            # deployment_status): about the commit deployed, naming the
            # environment and the run or image its payload carries, so what
            # production runs moves as its deploy ends, and an app update's
            # apply reads how its own deployment stands. A release that ended
            # asks, since who approved it, its subject and its pull request are
            # only read, and its record is kept from the read; every other
            # environment's deployment is told whole.
            "deployment_status": EventFact(
                _READ[readings.REPOSITORY_KIND],
                "deployments",
                {
                    "environment": "/deployment/environment",
                    "run": "/deployment/payload/run",
                    "image": "/deployment/payload/image",
                    "state": "/deployment_status/state",
                    "description": "/deployment_status/description",
                    "url": "/deployment_status/log_url",
                    # When the read says it was made, so its place among the rest holds.
                    "created_at": "/deployment/created_at",
                },
                about="/deployment/sha",
                about_is="sha",
                said_at=("/deployment_status/updated_at", "/deployment_status/created_at"),
                asks_when=lambda said: said["environment"] == PRODUCTION and said["state"] in ENDED_STATES,
                asking={
                    "action": "created",
                    "deployment_status": {
                        "id": 5,
                        "state": "success",
                        "description": "Live: passed its health check, and the host is its release",
                        "environment": "production",
                        "target_url": "https://github.com/example/app/actions/runs/7/job/8",
                        "log_url": "https://github.com/example/app/actions/runs/7/job/8",
                        "created_at": "2026-01-15T11:06:05Z",
                        "updated_at": "2026-01-15T11:06:05Z",
                    },
                    "deployment": {
                        "id": 4,
                        "sha": "89abcdef0123456789abcdef0123456789abcdef",
                        "ref": "main",
                        "task": "deploy",
                        "payload": {"image": f"ghcr.io/example/app/composition@sha256:{'a' * 64}"},
                        "environment": "production",
                        "created_at": "2026-01-15T11:05:00Z",
                        "updated_at": "2026-01-15T11:06:05Z",
                    },
                    "repository": {"full_name": "example/app"},
                },
                example={
                    "action": "created",
                    "deployment_status": {
                        "id": 3,
                        "state": "in_progress",
                        "description": "",
                        "environment": "web-01",
                        "target_url": "https://hq.example.com/automation/runs/00000000-0000-4000-8000-000000000001/",
                        "log_url": "https://hq.example.com/automation/runs/00000000-0000-4000-8000-000000000001/",
                        "created_at": "2026-01-15T12:01:05Z",
                        "updated_at": "2026-01-15T12:01:05Z",
                    },
                    "deployment": {
                        "id": 2,
                        "sha": "0123456789abcdef0123456789abcdef01234567",
                        "ref": "0123456789abcdef0123456789abcdef01234567",
                        "task": "deploy",
                        "payload": {"run": "00000000-0000-4000-8000-000000000001"},
                        "environment": "web-01",
                        "created_at": "2026-01-15T12:00:00Z",
                        "updated_at": "2026-01-15T12:01:05Z",
                    },
                    "repository": {"full_name": "example/app"},
                },
            ),
            # A job's lifecycle, as GitHub's job object says it
            # (docs.github.com, REST workflow jobs): the one event that says a
            # check started, and which runner took it. One that failed asks,
            # since its log says why.
            "workflow_job": EventFact(
                _READ[readings.PULL_REQUEST_KIND],
                "check_runs",
                {
                    "name": "/workflow_job/name",
                    "status": "/workflow_job/status",
                    "conclusion": "/workflow_job/conclusion",
                    "started_at": "/workflow_job/started_at",
                    "completed_at": "/workflow_job/completed_at",
                    "url": "/workflow_job/html_url",
                },
                beside={
                    "runner": "/workflow_job/runner_name",
                    "branch": "/workflow_job/head_branch",
                    "default_branch": "/repository/default_branch",
                },
                about="/workflow_job/head_sha",
                said_at=("/workflow_job/completed_at", "/workflow_job/started_at", "/workflow_job/created_at"),
                asks_when=lambda said: said["conclusion"] in FAILING_CONCLUSIONS,
                asking={
                    "action": "completed",
                    "workflow_job": {
                        "id": 2,
                        "run_id": 1,
                        "head_sha": "0123456789abcdef0123456789abcdef01234567",
                        "html_url": "https://github.com/example/app/actions/runs/1/job/2",
                        "status": "completed",
                        "conclusion": "failure",
                        "created_at": "2026-01-15T12:00:00Z",
                        "started_at": "2026-01-15T12:00:05Z",
                        "completed_at": "2026-01-15T12:01:05Z",
                        "name": "build",
                        "runner_name": "example-runner",
                        "workflow_name": "CI",
                        "head_branch": "renovate/example",
                    },
                    "repository": {"full_name": "example/app"},
                },
                example={
                    "action": "completed",
                    "workflow_job": {
                        "id": 2,
                        "run_id": 1,
                        "head_sha": "0123456789abcdef0123456789abcdef01234567",
                        "html_url": "https://github.com/example/app/actions/runs/1/job/2",
                        "status": "completed",
                        "conclusion": "success",
                        "created_at": "2026-01-15T12:00:00Z",
                        "started_at": "2026-01-15T12:00:05Z",
                        "completed_at": "2026-01-15T12:01:05Z",
                        "name": "build",
                        "runner_name": "example-runner",
                        "workflow_name": "CI",
                        "head_branch": "main",
                    },
                    "repository": {"full_name": "example/app", "default_branch": "main"},
                },
            ),
            # A run's start, progress and end, as GitHub's webhook payload
            # says them (docs.github.com, webhook events and payloads,
            # workflow_run): about the commit it ran on, it stands as the
            # newest run of its workflow on its branch.
            "workflow_run": EventFact(
                _READ[readings.WORKFLOW_RUN_KIND],
                "",
                {
                    # What a deployment's log names its run by, so the run under way is found.
                    "id": "/workflow_run/id",
                    "name": "/workflow_run/name",
                    "branch": "/workflow_run/head_branch",
                    "event": "/workflow_run/event",
                    "status": "/workflow_run/status",
                    "conclusion": "/workflow_run/conclusion",
                    "url": "/workflow_run/html_url",
                    "created_at": "/workflow_run/created_at",
                    "updated_at": "/workflow_run/updated_at",
                },
                beside={"default_branch": "/repository/default_branch"},
                about="/workflow_run/head_sha",
                about_is="sha",
                said_at=("/workflow_run/updated_at", "/workflow_run/created_at"),
                asks_when=_run_asks,
                asking={
                    "action": "completed",
                    "workflow_run": {
                        **_WORKFLOW_RUN,
                        "head_branch": "example-feature",
                        "event": "pull_request",
                        "status": "completed",
                        "conclusion": "success",
                        "updated_at": "2026-01-15T12:04:00Z",
                    },
                    "repository": {"full_name": "example/app", "default_branch": "main"},
                },
                example={
                    "action": "in_progress",
                    "workflow_run": _WORKFLOW_RUN,
                    "repository": {"full_name": "example/app", "default_branch": "main"},
                },
            ),
            # An app's checks of a commit as they ended, as GitHub's webhook
            # payload says them (docs.github.com, webhook events and payloads,
            # check_suite), as one check named for the app
            # (``github_estate.laid``): all that is told of an app other than
            # GitHub Actions, so one asks, since its checks and why one failed
            # are only read. Each of GitHub Actions' suites is one run, whose
            # jobs and end have events of their own.
            "check_suite.completed": EventFact(
                _READ[readings.PULL_REQUEST_KIND],
                "check_runs",
                {
                    "name": "/check_suite/app/name",
                    "status": "/check_suite/status",
                    "conclusion": "/check_suite/conclusion",
                    "completed_at": "/check_suite/updated_at",
                },
                about="/check_suite/head_sha",
                said_at=("/check_suite/updated_at", "/check_suite/created_at"),
                # What tells an app's suite from one check, and GitHub Actions'
                # suites from another app's.
                beside={"app": "/check_suite/app/slug"},
                asks_when=lambda said: said["app"] != readings.ACTIONS,
                asking={
                    "action": "completed",
                    "check_suite": {
                        "id": 8,
                        "head_branch": "main",
                        "head_sha": "456789abcdef0123456789abcdef0123456789ab",
                        "status": "completed",
                        "conclusion": "failure",
                        "url": "https://api.github.com/repos/example/app/check-suites/8",
                        "created_at": "2026-01-15T12:00:00Z",
                        "updated_at": "2026-01-15T12:04:00Z",
                        "app": {"slug": "example-scan", "name": "Example Scan"},
                    },
                    "repository": {"full_name": "example/app"},
                },
                example={
                    "action": "completed",
                    "check_suite": {
                        "id": 9,
                        "head_branch": "main",
                        "head_sha": "456789abcdef0123456789abcdef0123456789ab",
                        "status": "completed",
                        "conclusion": "success",
                        "url": "https://api.github.com/repos/example/app/check-suites/9",
                        "created_at": "2026-01-15T12:00:00Z",
                        "updated_at": "2026-01-15T12:04:00Z",
                        "app": {"slug": readings.ACTIONS, "name": "GitHub Actions"},
                    },
                    "repository": {"full_name": "example/app"},
                },
            ),
            # A pull request's change, as GitHub's webhook payload says it
            # (docs.github.com, webhook events and payloads, pull_request):
            # about its head commit, it opens, moves, renames, labels and
            # closes the open pull request at once.
            "pull_request": EventFact(
                _READ[readings.PULL_REQUEST_KIND],
                "",
                {
                    "number": "/pull_request/number",
                    "title": Text("/pull_request/title"),
                    "url": "/pull_request/html_url",
                    "author": "/pull_request/user/login",
                    "draft": "/pull_request/draft",
                    "branch": "/pull_request/head/ref",
                    "base_branch": "/pull_request/base/ref",
                    "created_at": "/pull_request/created_at",
                    "updated_at": "/pull_request/updated_at",
                },
                beside={
                    "action": "/action",
                    "state": "/pull_request/state",
                    "label": "/label/name",
                    # The branch an edit moved it from, only where it moved it.
                    "base_was": "/changes/base/ref/from",
                },
                about="/pull_request/head/sha",
                about_is="head",
                said_at=("/pull_request/updated_at", "/pull_request/created_at"),
                asks_when=_pull_asks,
                asking={
                    "action": "opened",
                    "number": 12,
                    "pull_request": _PULL_REQUEST,
                    "repository": {"full_name": "example/app"},
                },
                example={
                    "action": "labeled",
                    "number": 12,
                    "pull_request": {**_PULL_REQUEST, "updated_at": "2026-01-15T12:06:00Z"},
                    "label": {"name": "example"},
                    "repository": {"full_name": "example/app"},
                },
            ),
            # A push, as GitHub's webhook payload says it (docs.github.com,
            # webhook events and payloads, push): about the commit its ref
            # moved to, at the repository's ``pushed_at``, which this payload
            # alone states in Unix seconds. One to the default branch moves its
            # head at once.
            "push": EventFact(
                _READ[readings.REPOSITORY_KIND],
                "",
                {
                    "pushed_at": "/repository/pushed_at",
                    "default_branch": "/repository/default_branch",
                    "head.url": "/head_commit/url",
                    "head.message": Text("/head_commit/message"),
                    "head.author": "/head_commit/author/username",
                    "head.date": "/head_commit/timestamp",
                },
                beside={
                    "ref": "/ref",
                    "created": "/created",
                    "deleted": "/deleted",
                    "author_name": Text("/head_commit/author/name"),
                },
                about="/after",
                about_is="head.sha",
                said_at=("/repository/pushed_at",),
                asks_when=_push_asks,
                asking={
                    "ref": "refs/heads/main",
                    "before": "0123456789abcdef0123456789abcdef01234567",
                    "after": "89abcdef0123456789abcdef0123456789abcdef",
                    "created": False,
                    "deleted": False,
                    "head_commit": {
                        "id": "89abcdef0123456789abcdef0123456789abcdef",
                        "message": "Add the example feature\n\nIts reason.",
                        "timestamp": "2026-01-15T12:10:00Z",
                        "url": "https://github.com/example/app/commit/89abcdef0123456789abcdef0123456789abcdef",
                        "author": {"name": "Example Person", "username": "example"},
                    },
                    "repository": {"full_name": "example/app", "pushed_at": 1768479000, "default_branch": "main"},
                },
                example={
                    "ref": "refs/heads/example-feature",
                    "before": "0" * 40,
                    "after": "89abcdef0123456789abcdef0123456789abcdef",
                    "created": True,
                    "deleted": False,
                    "head_commit": {
                        "id": "89abcdef0123456789abcdef0123456789abcdef",
                        "message": "Add the example feature\n\nIts reason.",
                        "timestamp": "2026-01-15T12:10:00Z",
                        "url": "https://github.com/example/app/commit/89abcdef0123456789abcdef0123456789abcdef",
                        "author": {"name": "Example Person", "username": "example"},
                    },
                    "repository": {"full_name": "example/app", "pushed_at": 1768479000, "default_branch": "main"},
                },
            ),
        },
    ),
}

WORKS_WITH = {
    "github_app": WorksWith(
        reads={
            "repositories": ("github.repository", "github.profile"),
            "pull requests": ("github.open_pull_request",),
            "workflows": ("github.workflow_run", "github.dependency_run"),
            "and more": ("github.delivery", "github.allowance", "github.webhook", "github.installation"),
        },
        changes={
            "pull requests": ("github.pull_request", "github.proposal", "github.firewall_path", "github.workflow"),
            "deploys": ("github.deployment", "github.delivery"),
            "an account someone connected": ("github.account",),
        },
    ),
}
