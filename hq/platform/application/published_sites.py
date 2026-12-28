"""The project published at each name."""

from urllib.parse import urlparse

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.projects.models import Project

from .domains import there
from .entity_links import entity_link
from .projection import projected


@projected
def published_projects() -> dict[str, dict[str, str]]:
    """Hostname to the project that publishes there, for the ones that do.

    An annotation, never a requirement. Most of what an operator runs has no
    repository of its own, and a service that cannot name a project is not
    thereby incomplete.
    """

    return {
        hostname: {
            "name": project.name,
            "slug": project.slug,
            "url": entity_link("project", project.slug).url,
        }
        for hostname, project in projects_by_hostname().items()
    }


@projected
def projects_by_hostname() -> dict[str, Project]:
    """The project publishing each name, keyed by that name.

    The one place that decides which project a service belongs to. Nothing
    points a project at infrastructure; a project that says where it is
    published has said which service it is, and reading that twice in two
    modules is two answers to one question.
    """

    found: dict[str, Project] = {}
    for project in there(Project.objects).exclude(public_url=""):
        hostname = urlparse(project.public_url).hostname
        if hostname:
            # Most recently updated wins a contested hostname: the model orders
            # by ``-updated_at``, and ``setdefault`` keeps the first. Two
            # projects claiming one name is a data problem, but picking the
            # stalest of them would be a worse answer than picking the freshest.
            found.setdefault(normalized_hostname(hostname), project)
    return found
