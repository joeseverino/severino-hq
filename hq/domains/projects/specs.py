"""The projects' commands and resource, declared on its domain in application/domains.py."""

from django.db.models import Exists, OuterRef, Q

from hq.domains.content.models import ContentItem
from hq.domains.docs_index.models import DocumentationRecord
from hq.domains.projects import services as projects
from hq.domains.projects.services import ProjectRow
from hq.platform.application import dependency_updates, pull_requests, registry_import
from hq.platform.application.contracts import Effect
from hq.platform.application.domains import records_of
from hq.platform.application.integration_specs import (
    CapabilitySpec,
    DetailRead,
    ListFilter,
    ListRead,
    ListSort,
    ListToggle,
    ResourceSpec,
)
from hq.platform.application.records.commands import acts_on
from hq.platform.application.resources import BoundedQuery, SearchText
from hq.platform.application.search_contracts import SearchDefinition
from hq.platform.application.security import Capability

from .models import PROJECT_CATEGORY_CHOICES, Project


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            "hq.import",
            "Import projects and assets from one file. Nothing is saved unless every record in it is valid.",
            Effect.REMOTE_WRITE,
            # The capabilities of the saves it runs, both of them.
            registry_import.REQUIRED_CAPABILITIES,
            registry_import.HQImportCommand,
            registry_import.execute_hq_import,
            subject_resource="projects",
            execution_notes=(
                "Validate every record before writing any.",
                "Create or update each record as its kind's create and update capabilities do, in one transaction.",
                "Keep a stored derived field that differs, and report it.",
                "Record one audit entry per record and one for the import.",
            ),
            label="Import projects and assets",
        ),
        CapabilitySpec(
            dependency_updates.DEPENDENCY_UPDATES,
            "Turn HQ's dependency update pull requests on or off for a project's repository, from the next run.",
            Effect.REMOTE_WRITE,
            records_of("projects").write,
            projects.DependencyUpdatesCommand,
            projects.set_dependency_updates,
            acts_on(records_of("projects")),
            needs=(projects.NAMES_REPOSITORY,),
            change=projects.switched,
            execution_notes=(
                "Turn updates on only while the repository passes its vulnerability-alerts check.",
                "Record the switch and who set it; the next update run reads it.",
            ),
            target_initial_fields=("dependency_updates",),
            label="Turn dependency updates on or off",
            variants=(("on", "Turn on updates"), ("off", "Turn off updates")),
            wants="turn dependency updates on or off for {target}",
            tools=("github_app",),
        ),
        CapabilitySpec(
            dependency_updates.RUN_NOW,
            "Ask Renovate for pull requests in every project that has dependency updates on.",
            # The controller's run opens pull requests on GitHub.
            Effect.INFRASTRUCTURE_CHANGE,
            # The ask is a controller read, which needs infrastructure as well.
            (records_of("projects").write, Capability.MANAGE_INFRASTRUCTURE),
            dependency_updates.DependencyRunCommand,
            dependency_updates.request_run,
            subject_resource="projects",
            needs=(dependency_updates.ANY_OPTED_IN,),
            execution_notes=(
                "Ask the controller for a run and wake it; it hands one token per account to the host.",
                "The run's outcome comes back as the github.dependency_run reading.",
            ),
            label="Update dependencies",
            tools=("github_app",),
        ),
    )


class ProjectQuery(BoundedQuery):
    query: SearchText = None


def _without(relation: str) -> Q:
    """The projects no record of ``relation`` names."""

    through = getattr(Project, relation).through
    return Q(~Exists(through.objects.filter(project=OuterRef("pk"))))


def _written(*kept: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Four projects, each written about differently, split into ``kept`` and the rest."""

    _bare, half, whole, idle = (
        Project.objects.create(name=name, slug=name.lower(), status=status)
        for name, status in (
            ("Bare", Project.Status.ACTIVE),
            ("Half", Project.Status.ACTIVE),
            ("Whole", Project.Status.ACTIVE),
            ("Idle", Project.Status.PAUSED),
        )
    )
    ContentItem.objects.create(title="Example writeup", slug="example-writeup").related_projects.add(half, whole)
    DocumentationRecord.objects.create(doc_id="rb-example", title="Example runbook").related_projects.add(whole, idle)
    return kept, tuple({"bare", "half", "whole", "idle"} - {*kept})


def _updating() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """A project the update run covers, kept, and one it does not, left out."""

    Project.objects.create(name="Updated", slug="updated", dependency_updates=True)
    Project.objects.create(name="Left", slug="left")
    return ("updated",), ("left",)


def _archived_last() -> tuple[str, str]:
    """An archived project named ahead of an active one still comes after it."""

    Project.objects.create(name="ZZZ active", slug="zzz-active", status=Project.Status.ACTIVE)
    Project.objects.create(name="AAA archived", slug="aaa-archived", status=Project.Status.ARCHIVED)
    return "zzz-active", "aaa-archived"


NO_CONTENT = ListToggle(
    "no_content",
    "No writeup",
    "True for only the projects no writeup or page names.",
    _without("content_items"),
    lambda: _written("bare", "idle"),
)
NO_DOCS = ListToggle(
    "no_docs",
    "No documents",
    "True for only the projects no document names.",
    _without("documentation_records"),
    lambda: _written("bare", "half"),
)
NEEDS_OUTPUT = ListToggle(
    "needs_output",
    "Active, nothing written yet",
    "True for only the active projects still missing a writeup or a document.",
    Q(status=Project.Status.ACTIVE) & (NO_CONTENT.keeps | NO_DOCS.keeps),
    lambda: _written("bare", "half"),
)
UPDATES_ON = ListToggle(
    "updates_on",
    "Updated by HQ's run",
    "True for only the projects HQ's dependency update run covers.",
    Q(dependency_updates=True),
    _updating,
)
FILTERS = (
    ListFilter("status", "Status", Project.Status.choices),
    ListFilter("category", "Category", PROJECT_CATEGORY_CHOICES),
)

# Each order the list is read in, the first where none is asked. Archived
# projects come last in every one, ranked so by ``list_projects``.
SORTS = (
    ListSort("name", "Name A–Z", ("archive_rank", "name"), example=_archived_last),
    *(
        ListSort(sort.name, sort.label, ("archive_rank", *sort.ordering))
        for sort in (
            ListSort("-name", "Name Z–A"),
            *ListSort.both("status", "Status"),
            *ListSort.both("category", "Category"),
            *ListSort.both("technologies_used", "Technology"),
        )
    ),
)


def resources() -> tuple[ResourceSpec, ...]:
    return (
        ResourceSpec(
            "projects",
            "Projects",
            "Projects and their safe cross-domain relationships.",
            Capability.READ,
            listing=ListRead(
                projects.list_projects,
                ProjectQuery,
                ProjectRow,
                sorts=SORTS,
                filters=FILTERS,
                toggles=(NEEDS_OUTPUT, NO_CONTENT, NO_DOCS, UPDATES_ON),
            ),
            detail=DetailRead(projects.get_project, example="media-server"),
            identifier="slug",
            search=SearchDefinition.of(
                Project,
                "slug",
                ("description", "technologies_used", "notes"),
                identifiers=("slug",),
                title_field="name",
            ),
            web_route="projects:list",
        ),
        # A project's repository's open pull requests, as its page shows them.
        pull_requests.spec(),
    )
