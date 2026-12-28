"""Projects' own figures for the dashboard: its card, and the active projects it lists."""

from typing import Any

from hq.platform.application.card_items import Counted
from hq.platform.application.derivations import derivation
from hq.platform.application.derived_inputs import repositories_judged
from hq.platform.application.projection import iso, projected
from hq.platform.application.routes import reverse
from hq.platform.application.sections import CALENDAR_ROWS, Card, card
from hq.platform.application.ui import counted, measured
lazy from hq.platform.application.entity_links import entity_link
lazy from hq.platform.application.github_estate import last_push, repository_for
lazy from hq.platform.application.linked import Linked
lazy from hq.platform.application.moments import moment
lazy from hq.platform.application.page_body import Empty, Section
lazy from hq.platform.application.page_reads import Remedy
lazy from hq.platform.application.security import Principal
lazy from hq.platform.application.short_lists import short_list
lazy from hq.platform.application.tables import Cell, Row

from .models import Project


def active_projects():
    return Project.objects.filter(status=Project.Status.ACTIVE)


@projected
def updates_reading() -> dict[str, int]:
    """The update pull requests open across the projects' repositories, whatever
    opens them, as Projects says each one's, and the alerts none of them answers."""

    addresses = Project.objects.exclude(repository_url="").values_list("repository_url", flat=True)
    # Two projects may share a repository, whose updates are counted once.
    read = {repo.name: repo for address in addresses if (repo := repository_for(address)) is not None}.values()
    return {
        "repositories": len(read),
        "open": sum(len(repo.update_pulls) for repo in read),
        "unmatched": sum(len(repo.unmatched_alerts) for repo in read),
    }


def projects() -> tuple[Card, ...]:
    """The updates waiting across the projects. How many projects
    are active is said once, over the dashboard's list of them."""

    reading = updates_reading()
    if not reading["repositories"]:
        return ()
    return card(
        id="hq.projects.updates",
        label=Counted(reading["open"], "Open update", "Open updates"),
        url=reverse("projects:list"),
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
        "last_push_at": iso(last_push(project)),
    }


@derivation("dashboard.projects", reads=("projects.Project", repositories_judged))
def _active() -> dict[str, Any]:
    """How many projects are active, and those whose repositories were pushed to last, those
    never pushed after, by name; a push is read per project, so every one is read."""

    def pushed(project: Project) -> tuple[bool, float, str]:
        at = last_push(project)
        return (at is None, -at.timestamp() if at is not None else 0.0, project.name)

    active = sorted(active_projects(), key=pushed)
    return {"count": len(active), "latest": [_project(project) for project in active[:CALENDAR_ROWS]]}


def panel(*, principal: Principal) -> Section:
    """The projects most recently changed. How many are active is said here
    and nowhere else on the dashboard."""

    active = _active()
    rows = [
        Row(
            (
                Cell.of(entity_link("project", row["slug"], label=row["name"])).beside(row["category_label"]),
                Cell(moment=moment(row["last_push_at"])),
            ),
            # Its category's color stands before its name (``data-category``, cards.css), which says it in words.
            data={"category": row["category"]},
        )
        for row in active["latest"]
    ]
    return Section(
        "Projects",
        short_list("Projects", rows)
        if rows
        else Empty("No active projects.", remedy=Remedy("Add one", reverse("projects:create"))),
        counted=False,
        aside=measured(active["count"], "active") if active["count"] else None,
        more=Linked("All projects", reverse("projects:list")) if rows else None,
    )
