"""The names HQ publishes to the internet, and the projects each one serves."""

from urllib.parse import urlparse

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.projects.models import Project

from .entity_links import entity_link
from .projection import projected
lazy from .service_declarations import declared_names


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
    for project in Project.objects.exclude(public_url=""):
        hostname = urlparse(project.public_url).hostname
        if hostname:
            # Most recently updated wins a contested hostname: the model orders
            # by ``-updated_at``, and ``setdefault`` keeps the first. Two
            # projects claiming one name is a data problem, but picking the
            # stalest of them would be a worse answer than picking the freshest.
            found.setdefault(normalized_hostname(hostname), project)
    return found


def public_sites() -> tuple[tuple[str, str, str], ...]:
    """Names HQ publishes to the internet, as (label, sub, url).

    A dashboard link to a site is a site HQ declares a public record for, so
    the list follows what HQ publishes now rather than a template's last edit.
    A name that is another one published here under a second name is left out.
    """

    projects, names = published_projects(), declared_names()
    # A wildcard is a rule about names, not a name anything answers at.
    public = {
        name for _, provider, hostnames in names.rows if provider.public_effect for name in hostnames if "*" not in name
    }
    return tuple(
        (name, projects.get(name, {}).get("name", ""), f"https://{name}")
        for name in sorted(public)
        if names.aliases.get(name) not in public
    )
