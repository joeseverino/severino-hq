"""Project commands and queries.

Web views, MCP tools, and management commands call this module.  It owns the
transaction, validation, persistence, audit attribution, and canonical result
shape; adapters only parse input and render output.
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass, fields, replace
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Value, When

from hq.domains.projects.models import PROJECT_CATEGORY_CHOICES, Project
from hq.platform.application.answer_fields import (
    LinkedContent,
    LinkedDocs,
    LinkedExpenses,
    PageUrl,
    RecordSlug,
    UpdatedAt,
)
from hq.platform.application.approval_subjects import Change
from hq.platform.application.checks import Need, Standing
from hq.platform.application.command_fields import Describe
from hq.platform.application.dependency_updates import Updater, last_run, updated_by
from hq.platform.application.domains import by_repository
from hq.platform.application.github_public import repository_key
from hq.platform.application.integration_specs import StoredRead
from hq.platform.application.record_errors import RecordConflict, RecordNotFound
from hq.platform.application.records.fields import Notes, OneOf, PublishedUrl, Slug
from hq.platform.application.records.links import newest_expenses, slugs
from hq.platform.application.records.saves import held, linked_saver, row
from hq.platform.application.security import Principal
from hq.platform.application.sensitivity import safe_doc_ids
lazy from hq.domains.control_plane.observations.github import DEPENDENCY_RUN_KIND, REPOSITORY_KIND
lazy from hq.platform.application.automation_sources import source_renamed
lazy from hq.platform.application.cadence import ask
lazy from hq.platform.application.doors import is_hq
lazy from hq.platform.application.entity_links import EntityLink, entity_link
lazy from hq.platform.application.github_estate import Repository, last_push, repositories, repository_for
lazy from hq.platform.application.plugins import installed_plugins
lazy from hq.platform.application.record_errors import Refused
lazy from hq.platform.application.references import Kind
lazy from hq.platform.application.repo_rules import STANDARD, rules_of
lazy from hq.platform.application.routes import reverse
lazy from hq.platform.core.audit import last_set
lazy from hq.platform.core.models import AuditLog

# A project's fields as its command writes them and its row reads them back, each said once.
type ProjectName = Annotated[str, Describe(api="Project name.")]
logger = logging.getLogger("severino.projects")

_CATEGORY = OneOf(PROJECT_CATEGORY_CHOICES)
_STATUS = OneOf(Project.Status.values)
type ProjectCategory = Annotated[str, _CATEGORY, Describe(api="What type of project it is.")]
type ProjectStatus = Annotated[str, _STATUS, Describe(api="Project status.")]
type ProjectDescription = Annotated[str, Describe(api="Short description. Empty when none was written.")]
type TechnologiesUsed = Annotated[str, Describe(api="Tools and technologies used.")]
type RepositoryUrl = Annotated[str, Describe(api="Where its code lives. Empty for none.")]
type DeploymentNotes = Annotated[str, Describe(api="How it is deployed.")]
type SecurityNotes = Annotated[str, Describe(api="What protects it, and what to watch.")]
type DependencyUpdates = Annotated[
    bool, Describe("Whether HQ's dependency update run covers its repository, opening pull requests there.")
]


def hq_sections(repository_url: str) -> tuple[tuple[str, str], ...]:
    """The sections of HQ built from the project repository at ``repository_url``: ``(name, url)``.

    An installed extension names the repository it is built from, and a
    project names its repository, so the two meet without either naming the
    other. The link opens the extension's first page in the nav.
    """

    repository = repository_key(repository_url)
    if not repository:
        return ()
    found = []
    for manifest in installed_plugins():
        if repository_key(manifest.source_repository) != repository or not manifest.navigation:
            continue
        home = min(manifest.navigation, key=lambda item: item.order)
        found.append((manifest.name, reverse(home.route)))
    return tuple(found)


def built_from(plugin_id: str) -> EntityLink | None:
    """The project an installed extension is built from, as a link to its page.

    The other end of ``hq_sections``: the extension names its repository and a
    project names the same one. None when no project does.
    """

    wanted = next(
        (repository_key(manifest.source_repository) for manifest in installed_plugins() if manifest.id == plugin_id),
        None,
    )
    project = by_repository().get(wanted) if wanted else None
    return entity_link("project", project.slug, label=project.name) if project else None


@dataclass(frozen=True, slots=True)
class ProjectCommand:
    name: ProjectName
    slug: Slug = ""
    category: ProjectCategory = "other"
    status: ProjectStatus = Project.Status.ACTIVE
    description: ProjectDescription = ""
    technologies_used: TechnologiesUsed = ""
    repository_url: RepositoryUrl = ""
    public_url: PublishedUrl = ""
    deployment_notes: DeploymentNotes = ""
    security_notes: SecurityNotes = ""
    notes: Notes = ""


def _row(project: Project) -> ProjectRow:
    fields = row(
        project,
        ProjectRow,
        url=entity_link(Kind.PROJECT, project.slug).url,
        technologies=project.tech_list,
        last_push_at=last_push(project),
    )
    if repository_key(project.repository_url):
        fields["updates"] = _updates(project)
    return fields


def serialize_project(project: Project) -> ProjectRecord:
    return {
        **_row(project),
        "relationships": {
            "assets": slugs(project.assets),
            "documentation": safe_doc_ids(project.documentation_records),
            "content": slugs(project.content_items),
            "expense_ids": newest_expenses(project.expenses),
        },
    }


def _updates(project: Project) -> Updates:
    """What HQ's update run has open in the repository, and when it last ran.

    A count the reading does not hold is None: a repository the App does not
    read, or whose Dependabot alerts GitHub refused, is not one with none.
    """

    repository = repository_for(project.repository_url)
    run = last_run(project.repository_url)
    updater = updated_by(project.dependency_updates, repository)
    return {
        "updated_by": updater,
        "open_pulls": len(repository.update_pulls) if repository is not None else None,
        "oldest_pull_days": repository.oldest_update_days if repository is not None else None,
        "unmatched_alerts": (
            len(repository.unmatched_alerts)
            if repository is not None and repository.dependabot_alerts is not None
            else None
        ),
        "last_run": row(run, UpdateRun) if run is not None else None,
    }


PROJECTS = StoredRead(
    # Archived projects rank last, which every declared sort orders by first.
    Project.objects.annotate(archive_rank=Case(When(status=Project.Status.ARCHIVED, then=Value(1)), default=Value(0))),
    _row,
    "slug",
    record=serialize_project,
    example="media-server",
)


save_project = linked_saver("projects", serialize_project)


# The repository check updates rest on: Renovate opens its security fixes from
# these alerts.
UPDATES_NEED = "vulnerability-alerts"


@dataclass(frozen=True, slots=True)
class DependencyUpdatesCommand:
    """Whether HQ's dependency update run covers the project's repository."""

    # Named as the project's own field, so a form opened on a project reads
    # its current value from the project's detail.
    dependency_updates: DependencyUpdates


@transaction.atomic
def set_dependency_updates(
    command: DependencyUpdatesCommand,
    *,
    current: Project,
) -> DependencyUpdatesSet:
    """Opt a project's repository in to dependency updates, or out. One opted
    in is asked a run of its own, and every run after covers it."""

    project = held(current)
    project.dependency_updates = command.dependency_updates
    project.full_clean()
    project.save()
    if project.dependency_updates:
        ask(reads=(DEPENDENCY_RUN_KIND,), subject=repository_key(project.repository_url))
    return {"ok": True, "project": serialize_project(project)}


NAMES_REPOSITORY = Need(
    "names-repository", lambda project: bool(project.repository_url), "Add a repository to this project first"
)


def switched(command: DependencyUpdatesCommand | None, project: Project) -> Change | Refused:
    """The switch as it stands and as it is asked for, the other way as a
    press is drawn, which goes on only while the repository passes
    ``UPDATES_NEED``."""

    on = not project.dependency_updates if command is None else command.dependency_updates
    if on and (refused := _updates_refusal(project)):
        return Refused(refused)
    return Change(
        kind="projects",
        key=project.slug,
        before={"dependency_updates": project.dependency_updates},
        after={"dependency_updates": on},
    )


def _updates_refusal(project: Project) -> str:
    """Why the switch cannot be turned on; "" when it can."""

    repository = repository_for(project.repository_url)
    if repository is not None and repository.archived:
        return "This repository is archived on GitHub, so nothing can update it."
    if (updater := updated_by(False, repository)) is None and repository is not None:
        return "This repository's workflows are not read yet. Enable it after they are."
    if updater not in {Updater.NONE, None}:
        return f"{updater.label} already updates this repository's dependencies."
    rules = rules_of(repository) if repository is not None else None
    if rules is not None and rules.state_of(UPDATES_NEED) == Standing.MET:
        return ""
    check = next(check for check in STANDARD if check.id == UPDATES_NEED)
    return f'Enable updates once "{check.label}" passes in Repo rules. {check.fix.text if check.fix else ""}'


def swept(kinds: Collection[str], *, principal: Principal) -> None:
    """Every repository the GitHub App reads is a project, from the reading a
    sweep just stored."""

    if REPOSITORY_KIND in kinds:
        sync_repositories(principal=principal)


def sync_repositories(*, principal: Principal) -> dict[str, Any]:
    """Make every repository the GitHub App reads a project.

    A repository is the project that holds its GitHub id, which follows it to
    a new name (``_follow``); else it joins the project whose URL names it,
    unless that one's own repository has another name now; else a project with no
    repository whose slug is the repository's name, which takes its URL; else
    a new project. Each is archived while its repository is (``_settle``).
    Nothing else on a project is changed and nothing is deleted, so a second pass over the same reading
    writes nothing.
    """

    read = sorted(repositories().items())
    names = {repository.record.id: repository_key(name) for name, repository in read if repository.record.id}
    known = {names.get(project.github_id, key): project for key, project in by_repository().items()}
    unattached = {project.slug.lower(): project for project in Project.objects.filter(repository_url="")}
    attached: list[str] = []
    created: list[str] = []
    settled: list[str] = []
    moved: list[str] = []
    for name, repository in read:
        key = repository_key(name)
        if not key:
            continue
        try:
            if (project := known.get(key)) is None:
                named = unattached.pop(repository.short.lower(), None)
                slug = _take_on(repository, named, principal=principal)["project"]["slug"]
                (attached if named else created).append(slug)
            elif repository_key(project.repository_url) != key:
                _follow(project, repository, principal=principal)
                moved.append(slug := project.slug)
            else:
                if _settle(project, repository, principal=principal):
                    settled.append(project.slug)
                if repository.record.id in (0, project.github_id):
                    continue
                slug = project.slug
        except (ValidationError, RecordConflict, RecordNotFound) as error:
            # One repository that cannot be a project must not stop the rest,
            # and the next sweep tries it again. One that never can is said
            # each time.
            logger.warning(
                "HQ could not make the repository %s a project: %s",
                repository.name,
                error,
                extra={"event": "projects.repository.refused"},
            )
            continue
        Project.objects.filter(slug=slug).update(github_id=repository.record.id or None)
    return {"attached": attached, "created": created, "settled": settled, "moved": moved}


def _follow(project: Project, repository: Repository, *, principal: Principal) -> None:
    """Move ``project`` to the name its repository has now, and the playbook
    source with it. One opted in to updates is read again, since what is read
    only of those was not read under the new name."""

    was = repository_key(project.repository_url)
    command = ProjectCommand(name=project.name, repository_url=_address(repository))
    save_project(command, principal=principal, current=project, sent=frozenset({"repository_url"}))
    source_renamed(was, repository.name)
    if project.dependency_updates:
        ask(reads=(REPOSITORY_KIND,), subject=repository.name)


def _address(repository: Repository) -> str:
    return f"https://github.com/{repository.name}"


def _settle(project: Project, repository: Repository, *, principal: Principal) -> bool:
    """Archive ``project`` as its repository is archived, or make it active
    again as that one is, and whether it did. A status someone chose stays."""

    was, now = Project.Status.ACTIVE, Project.Status.ARCHIVED
    if not repository.archived:
        was, now = now, was
    if project.status != was or _status_chosen(project):
        return False
    command = ProjectCommand(name=project.name, status=now)
    save_project(command, principal=principal, current=project, sent=frozenset({"status"}))
    return True


def _status_chosen(project: Project) -> bool:
    """Whether someone chose the status ``project`` holds, by the event that
    last set it: a change HQ did not make, or a project made in any but the
    status a new one takes unasked."""

    event = last_set(project, "status")
    if event is not None and is_hq(event.actor, event.interface):
        return False
    changed = event is not None and event.action == AuditLog.Action.UPDATED
    return changed or project.status != Project.Status.ACTIVE


def _take_on(repository: Repository, named: Project | None, *, principal: Principal) -> dict[str, Any]:
    """Attach ``repository`` to ``named``, or make it a project of its own."""

    url = _address(repository)
    if named is not None:
        kept = {field.name: getattr(named, field.name) for field in fields(ProjectCommand)}
        command = replace(ProjectCommand(**kept), repository_url=url)
        return save_project(command, principal=principal, current=named)
    status = Project.Status.ARCHIVED if repository.archived else Project.Status.ACTIVE
    return save_project(ProjectCommand(name=repository.short, status=status, repository_url=url), principal=principal)


class UpdateRun(TypedDict):
    """How the latest dependency update run that covered the repository went."""

    outcome: Annotated[
        str,
        Describe("How it ended: `ok`, `failed` or `timeout`, or `handed_off` while it still runs."),
    ]
    started_at: Annotated[str | None, Describe("When it started, an ISO 8601 date-time.")]
    finished_at: Annotated[str | None, Describe("When it ended, an ISO 8601 date-time; null while it still runs.")]


class Updates(TypedDict):
    """What updates the repository's dependencies, what is open there, and HQ's latest run of it, null
    before any; a value it could not read is null."""

    updated_by: Annotated[
        Updater | None,
        Describe(
            "What keeps its dependencies up to date: `hq` for HQ's update run, `renovate` or `dependabot` for"
            " one its own workflows run, `none` for nothing; null where the GitHub App does not read it."
        ),
    ]
    open_pulls: Annotated[int | None, Describe("How many dependency update pull requests are open in the repository.")]
    oldest_pull_days: Annotated[
        int | None, Describe("How many days the oldest of them has been open; null when none is.")
    ]
    unmatched_alerts: Annotated[int | None, Describe("Open Dependabot alerts with no open update pull request.")]
    last_run: UpdateRun | None


class ProjectRow(TypedDict):
    """One project; `updates` only where its repository is on GitHub."""

    slug: RecordSlug
    url: PageUrl
    name: ProjectName
    category: ProjectCategory
    status: ProjectStatus
    description: ProjectDescription
    technologies: Annotated[list[str], Describe("The technologies it uses, in the order they were written.")]
    repository_url: RepositoryUrl
    public_url: PublishedUrl
    last_push_at: Annotated[
        str | None,
        Describe(
            "When its repository was last pushed to, an ISO 8601 date-time; null where the GitHub App does not read it."
        ),
    ]
    dependency_updates: DependencyUpdates
    deployment_notes: DeploymentNotes
    security_notes: SecurityNotes
    notes: Notes
    updated_at: UpdatedAt
    updates: NotRequired[Updates]


class ProjectLinks(TypedDict):
    """The records a project is linked to."""

    assets: Annotated[list[str], Describe("The slugs of the assets this project uses, sorted.")]
    content: LinkedContent
    documentation: LinkedDocs
    expense_ids: LinkedExpenses


class ProjectRecord(ProjectRow):
    """One project with the records it is linked to."""

    relationships: ProjectLinks


class DependencyUpdatesSet(TypedDict):
    """The project, with its dependency updates as the call left them."""

    ok: Literal[True]
    project: ProjectRecord
