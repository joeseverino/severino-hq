"""Projects' own figures for the dashboard: its card, and the active projects it lists."""

from typing import Any

from hq.platform.application.card_items import Counted
from hq.platform.application.projection import iso, read_once
from hq.platform.application.routes import reverse
from hq.platform.application.sections import CALENDAR_ROWS, Card, card
from hq.platform.application.ui import counted
lazy from hq.platform.application.github_estate import last_push, repository_for

from .models import Project
lazy from .specs import UPDATES_ON


def active_projects():
    return Project.objects.filter(status=Project.Status.ACTIVE)


def projects_reading() -> dict[str, int]:
    return read_once(
        "sections.projects",
        lambda: {
            "active": active_projects().count(),
        },
    )


def updates_reading() -> dict[str, int]:
    """The update pull requests open across the projects HQ updates, and the
    alerts none of them answers."""

    def load() -> dict[str, int]:
        opted = list(Project.objects.filter(UPDATES_ON.keeps).exclude(repository_url="").only("repository_url"))
        read = [repo for project in opted if (repo := repository_for(project.repository_url)) is not None]
        return {
            "projects": len(opted),
            "open": sum(len(repo.update_pulls) for repo in read),
            "unmatched": sum(len(repo.unmatched_alerts) for repo in read),
        }

    return read_once("sections.updates", load)


def projects() -> tuple[Card, ...]:
    """The updates waiting across the projects HQ updates. How many projects
    are active is said once, over the dashboard's list of them."""

    reading = updates_reading()
    if not reading["projects"]:
        return ()
    return card(
        id="hq.projects.updates",
        label=Counted(reading["open"], "Open update", "Open updates"),
        url=f"{reverse('projects:list')}?updates_on=1",
        detail=counted(
            reading["unmatched"], "security alert with no update open", "security alerts with no update open"
        )
        if reading["unmatched"]
        else "",
    )


def _project(project: Project) -> dict[str, Any]:
    return {
        "slug": project.slug,
        "name": project.name,
        "category": project.category,
        "category_label": project.get_category_display(),
        "repository_url": project.repository_url,
        "public_url": project.public_url,
        "last_push_at": iso(last_push(project)),
    }


def recent_active_projects() -> list[dict[str, Any]]:
    """The active projects whose repositories were pushed to last, those
    never pushed after, by name; a push is read per project, so every one is read."""

    def pushed(project: Project) -> tuple[bool, float, str]:
        at = last_push(project)
        return (at is None, -at.timestamp() if at is not None else 0.0, project.name)

    return [_project(project) for project in sorted(active_projects(), key=pushed)[:CALENDAR_ROWS]]
