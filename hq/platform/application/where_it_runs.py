"""A project from the side of what serves it, and names in its notes as links.

Nothing points a project at infrastructure: where it is published names its
service (``published_sites``), which knows the machine and container answering
for it. A machine or document a free-text note names is a link wherever HQ
knows the name, and plain text everywhere else.
"""

import re
from dataclasses import dataclass, replace
from urllib.parse import urlparse

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.domains.docs_index.models import DocumentationRecord

from .entity_links import EntityLink, container_link, entity_link
from .projection import projected
from .quoted import Quoted
lazy from . import services
lazy from .containers.running import container_watchers
lazy from .domains import there
lazy from .infrastructure import enabled_resources
lazy from .services import alias_target


@dataclass(frozen=True, slots=True)
class RunsOn:
    """The service a project is published as, and what answers for it."""

    service: EntityLink
    machine: EntityLink | None = None
    container: EntityLink | None = None


def where_it_runs(public_url: str) -> RunsOn | None:
    """Where the thing published at ``public_url`` runs; None when no service
    HQ knows answers at that name."""

    hostname = normalized_hostname(urlparse(str(public_url or "")).hostname or "")
    if not hostname:
        return None
    wanted = alias_target(hostname) or hostname
    service = next((found for found in services.service_catalog() if found.hostname == wanted), None)
    if service is None:
        return None
    answers = service.answers
    watcher = container_watchers().get((answers.machine, answers.container), "")
    return RunsOn(
        service=entity_link("service", service.hostname),
        machine=entity_link("machine", answers.machine) if answers.machine else None,
        container=container_link(answers.machine, answers.container, watcher) if answers.container else None,
    )


@projected
def _named() -> dict[str, EntityLink]:
    """Every name a note can link, by the name as written, lower case. A
    title of one word is a word of any sentence, so it names no document."""

    found: dict[str, EntityLink] = {}
    for title, doc_id in there(DocumentationRecord.objects).values_list("title", "doc_id"):
        if len(str(title).split()) > 1:
            found[str(title).casefold()] = entity_link("document", doc_id, label=title)
    for resource in enabled_resources():
        name = str(resource.spec.get("name") or "") if resource.kind == MACHINE_KIND else ""
        if name:
            found[name.casefold()] = entity_link("machine", name)
    return found


def named_links(text: str) -> tuple[EntityLink | str, ...]:
    """``text`` in order, as plain stretches and the links of the names in it.

    A name is matched whole, whatever its case, and the longest name wins
    where one contains another. ``Quoted`` text was written by someone who
    means nothing HQ knows by it, so it links nothing.
    """

    if isinstance(text, Quoted):
        return (text,) if text else ()
    text = str(text or "")
    named = {name: link for name, link in _named().items() if len(name) > 2} if text.strip() else {}
    if not named:
        return (text,) if text else ()
    pattern = re.compile(
        r"(?<![\w-])(" + "|".join(re.escape(name) for name in sorted(named, key=len, reverse=True)) + r")(?![\w-])",
        re.IGNORECASE,
    )
    parts: list[EntityLink | str] = []
    at = 0
    for match in pattern.finditer(text):
        if match.start() > at:
            parts.append(text[at : match.start()])
        # As the note wrote it, leading where the name leads.
        parts.append(replace(named[match.group(1).casefold()], label=match.group(1)))
        at = match.end()
    if at < len(text):
        parts.append(text[at:])
    return tuple(parts)
