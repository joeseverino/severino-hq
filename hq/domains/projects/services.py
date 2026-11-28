"""Project commands and queries.

Web views, MCP tools, and management commands call this module.  It owns the
transaction, validation, persistence, audit attribution, and canonical result
shape; adapters only parse input and render output.
"""

import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from functools import partial
from typing import Annotated, Any, Literal, NotRequired, TypedDict, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Value, When

from hq.domains.content.content_sync import ContentSyncError, sync_content_index
from hq.domains.projects.github import GitHubMetadataError, fetch_last_push
from hq.domains.projects.models import PROJECT_CATEGORY_CHOICES, Project
from hq.platform.application.answer_fields import (
    LinkedContent,
    LinkedDocs,
    LinkedExpenses,
    PageUrl,
    RecordSlug,
    UpdatedAt,
)
from hq.platform.application.command_fields import Describe
from hq.platform.application.domains import records_of
from hq.platform.application.github_public import repository_key
from hq.platform.application.outbound_work import OutboundWork
from hq.platform.application.projection import addressable, iso, listing, projection_scope, read_once
from hq.platform.application.record_errors import RecordConflict, RecordNotFound
from hq.platform.application.record_fields import Notes, PublishedUrl, Slug, one_of
from hq.platform.application.record_links import linked
from hq.platform.application.record_saves import Held, held, linked_saver, row
from hq.platform.application.refusal_codes import Code
from hq.platform.application.refusal_status import RefusalEnvelope, refusal_of, refuse
from hq.platform.application.security import Principal
from hq.platform.application.standards import Standing
from hq.platform.application.ui import counted
from hq.platform.core.audit import record_event
from hq.platform.core.models import AuditLog
lazy from hq.platform.application import capabilities
lazy from hq.platform.application.action_links import READ_NOW_CAPABILITY
lazy from hq.platform.application.dependency_updates import last_run
lazy from hq.platform.application.entity_links import EntityLink, entity_link
lazy from hq.platform.application.github_estate import Repository, repositories, repository_for
lazy from hq.platform.application.github_posture import STANDARD, posture_of
lazy from hq.platform.application.moments import moment
lazy from hq.platform.application.plugins import installed_plugins
lazy from hq.platform.application.references import Kind
lazy from hq.platform.application.routes import reverse

# A project's fields as its command writes them and its row reads them back, each said once.
type ProjectName = Annotated[str, Describe("What the project is called.")]
logger = logging.getLogger("severino.projects")

_CATEGORY = one_of(PROJECT_CATEGORY_CHOICES)
_STATUS = one_of(Project.Status.values)
type ProjectCategory = Annotated[_CATEGORY, Describe("What type of project it is.")]
type ProjectStatus = Annotated[_STATUS, Describe("Where it stands.")]
type ProjectDescription = Annotated[
    str, Describe("What it is, in a sentence or two.", api="Empty when none was written.")
]
type TechnologiesUsed = Annotated[str, Describe("What it is built with.")]
type RepositoryUrl = Annotated[str, Describe("Where its code lives.", api="Empty for none.")]
type DeploymentNotes = Annotated[str, Describe("How it is deployed.")]
type SecurityNotes = Annotated[str, Describe("What protects it, and what to watch.")]
type DependencyUpdates = Annotated[
    bool, Describe("Whether HQ's dependency update run covers its repository, opening pull requests there.")
]

_PROJECT = Held("That project was not found.", "That project changed after it was read.")


def projects_by_repository() -> dict[str, Project]:
    """Every project that names a GitHub repository, by its ``repository_key``.

    Read once per projection. Look one up with ``repository_key`` of the other
    side's URL or name.
    """

    def load() -> dict[str, Project]:
        found = {}
        for project in Project.objects.exclude(repository_url=""):
            if key := repository_key(project.repository_url):
                found[key] = project
        return found

    return read_once("projects.by_repository", load)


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
        "",
    )
    project = projects_by_repository().get(wanted) if wanted else None
    return entity_link("project", project.slug, label=project.name) if project else None


GitHubFetcher = Callable[..., datetime | None]
ContentSync = Callable[[], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ProjectCommand:
    name: ProjectName
    slug: Slug = ""
    category: ProjectCategory = "other"
    status: ProjectStatus = Project.Status.IDEA
    description: ProjectDescription = ""
    technologies_used: TechnologiesUsed = ""
    repository_url: RepositoryUrl = ""
    public_url: PublishedUrl = ""
    deployment_notes: DeploymentNotes = ""
    security_notes: SecurityNotes = ""
    notes: Notes = ""


def last_push(project: Project) -> datetime | None:
    """When the project's repository last moved: GitHub's reading of it where
    the App reads it, else the public read a refresh stored."""

    repository = repository_for(project.repository_url)
    return (moment(repository.pushed_at) if repository is not None else None) or project.last_push_at


def serialize_project(project: Project, *, relationships: bool = False) -> dict[str, Any]:
    fields = row(
        project,
        ProjectRow,
        url=entity_link(Kind.PROJECT, project.slug).url,
        technologies=project.tech_list,
        last_push_at=last_push(project),
    )
    if repository_key(project.repository_url):
        fields["updates"] = _updates(project)
    return linked(fields, project, relationships=relationships, assets=project.assets)


def _updates(project: Project) -> dict[str, Any]:
    """What HQ's update run has open in the repository, and when it last ran.

    A count the reading does not hold is None: a repository the App does not
    read, or whose Dependabot alerts GitHub refused, is not one with none.
    """

    repository = repository_for(project.repository_url)
    read = repository is not None
    run = last_run(project.repository_url)
    return {
        "open_pulls": len(repository.update_pulls) if read else None,
        "oldest_pull_days": repository.oldest_update_days if read else None,
        "unmatched_alerts": (
            len(repository.unmatched_alerts) if read and repository.dependabot_alerts is not None else None
        ),
        "last_run": run.as_record() if run is not None else None,
    }


def list_projects(*, limit: int = 50) -> dict[str, Any]:
    # Archived projects rank last, which every declared sort orders by first.
    rows = Project.objects.annotate(
        archive_rank=Case(When(status=Project.Status.ARCHIVED, then=Value(1)), default=Value(0))
    )
    # Every item reads the same stored GitHub reading.
    with projection_scope():
        return listing(rows, serialize_project, limit=limit)


def get_project(slug: str) -> dict[str, Any]:
    return addressable(Project, serialize_project, slug)


def refresh_project(
    slug: str,
    *,
    principal: Principal,
    github_fetcher: GitHubFetcher = fetch_last_push,
    content_sync: ContentSync = sync_content_index,
) -> dict[str, Any]:
    """Refresh external project metadata through injected integration gateways.

    A repository the GitHub App reads is refreshed by asking the controller to
    read that connection now; one it does not read falls back to the anonymous
    public read of when it was last pushed.
    """

    try:
        project = Project.objects.get(slug=slug)
    except Project.DoesNotExist as exc:
        raise RecordNotFound("That project was not found.") from exc

    result: dict[str, Any] = {"ok": True, "content": None, "github": None, "github_app": None}
    if slug == settings.CONTENT_INDEX_PROJECT_SLUG:
        try:
            stats = content_sync()
            # The sum of a content sync over many rows, which no one row's signal writes.
            # ast-grep-ignore: row-change-recorded-by-its-signal
            record_event(
                action=AuditLog.Action.UPDATED,
                obj=project,
                type_label="Project",
                message="Updated the site's content.",
                metadata=stats,
            )
            result["content"] = {"ok": True, **stats}
        except ContentSyncError as exc:
            result["content"] = {"ok": False, "error": str(exc)}

    if not project.repository_url:
        result["github"] = {"ok": False, "error": "This project has no GitHub repository address."}
        return result

    app = request_app_read(project.repository_url, principal=principal)
    if app is not None:
        result["github_app"] = app
        if app["ok"]:
            # The App's reading is where a project's last push is read from, so nothing is copied.
            result["github"] = {"ok": True, "last_push_at": iso(app.pop("pushed_at")) or None}
            return result

    try:
        pushed_at = github_fetcher(project.repository_url)
    except GitHubMetadataError as exc:
        result["github"] = {"ok": False, "error": str(exc)}
        return result

    if pushed_at is None:
        result["github"] = {"ok": False, "error": "GitHub did not say when this repository was last pushed."}
        return result
    result["github"] = _record_push(project, pushed_at)
    return result


def request_app_read(repository_url: str, *, principal: Principal) -> dict[str, Any] | None:
    """Ask the controller to read the GitHub App connection that reads this repository.

    None when the App does not read it, leaving the anonymous public read the
    only source. Otherwise the Connections page's Read now, through the same
    capability, which alone decides whether this principal may wake the
    controller and whether policy holds the request for a person. The project
    page's pull requests, checks and workflows follow on the controller's next pass.
    """

    repository = repository_for(repository_url)
    connection_ref = str(repository.record.get("connection_ref") or "") if repository else ""
    if not connection_ref:
        return None
    # Asked once for each refresh that runs, which its own key already holds
    # to once, so a key of its own is fresh each time.
    answer = capabilities.run_capability(
        READ_NOW_CAPABILITY,
        {"connection_refs": [connection_ref]},
        principal=principal,
        idempotency_key=f"refresh:{secrets.token_urlsafe(18)}",
    ).answer
    # One held for approval stands nowhere yet: nothing was asked.
    if answer.get("ok") and answer.get("standing"):
        return {
            "ok": True,
            "connection_ref": connection_ref,
            "message": str(answer.get("message") or ""),
            "pushed_at": _pushed_at(repository.record.get("pushed_at")),
        }
    return {
        "ok": False,
        "connection_ref": connection_ref,
        "error": str(answer.get("message") or "The controller was not asked.")
        if answer.get("ok")
        else refusal_of(answer).message,
    }


def _pushed_at(stamp: Any) -> datetime | None:
    """The App's last read of when the repository moved, if it read one."""

    return moment(stamp)


def _record_push(project: Project, pushed_at: datetime) -> dict[str, Any]:
    """Persist when a repository the App does not read last moved, as the public read said."""

    with transaction.atomic():
        project = held(Project, _PROJECT, {"pk": project.pk}, None)
        project.last_push_at = pushed_at
        # `updated_at` is left out on purpose: it is the record's last edit,
        # and reading GitHub is not an operator edit. It is also the
        # `expected_updated_at` token, which a refresh must not invalidate
        # mid-edit.
        project.save(update_fields=["last_push_at"])
    return {"ok": True, "last_push_at": iso(pushed_at)}


REFRESH = "project.refresh"


def refresh_summary(result: dict[str, Any]) -> str:
    """What a refresh did, in a sentence a person reads when it ends."""

    said = []
    content = result.get("content")
    if content and content["ok"]:
        said.append(
            f"Read {counted(content['total'], 'writeup or page', 'writeups and pages')} from the site "
            f"({content['created']} new, {content['updated']} changed)."
        )
    elif content:
        said.append(f"The site's list of writeups and pages could not be read: {content['error']}")
    app, github = result.get("github_app"), result.get("github")
    if app and app["ok"]:
        said.append(app["message"])
    else:
        if app:
            said.append(f"GitHub was not read: {app['error']}")
        if github and github["ok"]:
            said.append("Read the last push from GitHub.")
        elif github:
            said.append(github["error"])
    return " ".join(said)


def _refresh(progress: Any, *, subject: str, principal: Principal) -> dict[str, Any]:
    progress("Reading GitHub.")
    result = refresh_project(subject, principal=principal)
    progress(refresh_summary(result), force=True)
    return result


def _known(slug: str) -> str:
    """A refresh is asked for a project HQ holds; any other is not found, as
    any command's unknown target is, before a job is recorded."""

    if not Project.objects.filter(slug=slug).exists():
        raise RecordNotFound("That project was not found.")
    return ""


def outbound_work() -> tuple[OutboundWork, ...]:
    """A refresh waits on GitHub and on the published site, so it is done off
    the request, one at a time, and says what it did as its last note."""

    return (
        OutboundWork(
            REFRESH,
            "Refresh a project",
            "Read a project's latest GitHub activity and published pages.",
            records_of("projects").write,
            _refresh,
            subject_label="Project",
            subject_help="The project to refresh.",
            subject_resource="projects",
            refuse=_known,
            verb="Refresh",
            execution_notes=(
                ("Where the GitHub App reads the repository, ask HQ to read that connection now, through Refresh."),
                (
                    "For a repository the App does not read, read its last push from GitHub's "
                    "public API, which needs no credential."
                ),
                "Save when it was last pushed to, and record who asked.",
            ),
        ),
    )


save_project = linked_saver("projects", partial(serialize_project, relationships=True), refusals=_PROJECT, links={})


DEPENDENCY_UPDATES = "project.dependency_updates.set"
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
    principal: Principal,
    current_slug: str,
    expected_updated_at: str | None = None,
) -> DependencyUpdatesSet | RefusalEnvelope:
    """Opt a project's repository in to dependency updates, or out.

    Only a project that names a repository, and turning updates on only while
    the repository passes ``UPDATES_NEED``. The switch records intent; the run
    that acts on it reads it later.
    """

    del principal
    project = held(Project, _PROJECT, {"slug": current_slug}, expected_updated_at)
    refused = _updates_refusal(project, enabling=command.dependency_updates)
    if refused:
        return refuse(Code.PRECONDITION, refused)
    if project.dependency_updates != command.dependency_updates:
        project.dependency_updates = command.dependency_updates
        project.full_clean()
        project.save()
    # A project serialized with its relationships is its record, as a read of one answers it.
    return {"ok": True, "project": cast(ProjectRecord, serialize_project(project, relationships=True))}


def _updates_refusal(project: Project, *, enabling: bool) -> str:
    """Why the switch cannot be set as asked; "" when it can."""

    if not project.repository_url:
        return "This project names no repository, so there is nothing to update."
    if not enabling:
        return ""
    repository = repository_for(project.repository_url)
    posture = posture_of(repository) if repository is not None else None
    if posture is not None and posture.state_of(UPDATES_NEED) == Standing.MET:
        return ""
    check = next(check for check in STANDARD if check.id == UPDATES_NEED)
    return f'Dependency updates need the repository check "{check.label}" ({check.id}) to pass first. {check.fix}'


def sync_repositories(*, principal: Principal) -> dict[str, Any]:
    """Make every repository the GitHub App reads a project.

    A repository joins the project whose URL names it; else a project with no
    repository whose slug is the repository's name, which takes its URL; else
    a new project, archived when the repository is. Nothing else on a project
    is changed and nothing is deleted, so a second pass over the same reading
    writes nothing.
    """

    known = set(projects_by_repository())
    unattached = {project.slug.lower(): project for project in Project.objects.filter(repository_url="")}
    attached: list[str] = []
    created: list[str] = []
    for name, repository in sorted(repositories().items()):
        key = repository_key(name)
        if not key or key in known:
            continue
        named = unattached.pop(repository.short.lower(), None)
        try:
            result = _take_on(repository, named, principal=principal)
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
        known.add(key)
        (attached if named else created).append(result["project"]["slug"])
    return {"attached": attached, "created": created}


def _take_on(repository: Repository, named: Project | None, *, principal: Principal) -> dict[str, Any]:
    """Attach ``repository`` to ``named``, or make it a project of its own."""

    url = f"https://github.com/{repository.name}"
    if named is not None:
        kept = {field.name: getattr(named, field.name) for field in fields(ProjectCommand)}
        command = replace(ProjectCommand(**kept), repository_url=url)
        return save_project(command, principal=principal, current_slug=named.slug)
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
    """What HQ's update run has open in the repository, and its latest run, null before any; a count it
    could not read is null."""

    open_pulls: Annotated[int | None, Describe("How many pull requests the update run has open in the repository.")]
    oldest_pull_days: Annotated[
        int | None, Describe("How many days the oldest of them has been open; null when none is.")
    ]
    unmatched_alerts: Annotated[
        int | None, Describe("How many open Dependabot alerts no open update pull request answers.")
    ]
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
        Describe("When its repository was last pushed to, an ISO 8601 date-time; null until HQ has read it."),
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
