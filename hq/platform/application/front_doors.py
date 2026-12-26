"""The servers whose Caddy takes its sites from a repository, and what each
serves there: read from the repository itself, where a folder named for the
machine (``front-door/<machine>/``) is the one place that says so. HQ keeps
no copy of a site; a change to one is its line in that file
(``site_publish``)."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.observations.caddy import CaddyRouteRecord
from hq.domains.control_plane.provider_adapters.adguard import DEFINITION as REWRITE
from hq.domains.control_plane.provider_adapters.caddy import CADDY_ROUTE_KIND
from hq.platform.core.network import host_of
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN

from .projection import projected
lazy from .connections.rows import connection_rows
lazy from .dependency_updates import owners
lazy from .facts import records_of
lazy from .github_estate import repositories
lazy from .github_public import repository_key
lazy from .infrastructure import enabled_resources
lazy from .locate import machines_index

# The snippet that forwards a site as it is, and the one that asks for sign-in first.
PLAIN, SIGNED_IN = "app", "signed_in"
_LINE = re.compile(r"import (?P<snippet>\S+) (?P<name>\S+) (?P<upstream>\S+)")


@dataclass(frozen=True, slots=True)
class Site:
    """One site of a server's Caddy, as its lines in git say it."""

    name: str
    snippet: str
    upstream: str
    note: str = ""

    @property
    def line(self) -> str:
        return f"import {self.snippet} {self.name} {self.upstream}"

    @property
    def text(self) -> str:
        """Its lines as the file holds them: its note directly above its own."""

        return f"# {self.note}\n{self.line}" if self.note else self.line

    @classmethod
    def read(cls, text: str) -> Site | None:
        """The site ``text`` holds, as ``text`` said it; None for none."""

        note, _, line = text.rpartition("\n")
        found = _LINE.fullmatch(line)
        return cls(note=note.removeprefix("#").strip(), **found.groupdict()) if found else None


@dataclass(frozen=True, slots=True)
class FrontDoor:
    """A server whose Caddy takes its sites from ``repository``, and the connection HQ reaches it through."""

    server: str
    connection_ref: str
    repository: str
    # Its folder as git names it, and when HQ read that.
    tree: str
    read_at: datetime | None
    snippets: tuple[str, ...]
    sites: tuple[Site, ...]

    @property
    def file(self) -> str:
        """The file of its sites, as ``controller/providers/caddy_publish.go`` names it."""

        return f"front-door/{self.server}/sites.caddy"

    def site(self, name: str) -> Site | None:
        return next((site for site in self.sites if site.name == name), None)

    @property
    def signs_in(self) -> bool:
        return SIGNED_IN in self.snippets

    def serves_apart(self, name: str) -> bool:
        """Whether its Caddy serves ``name`` from the text a person reviews, which no line may name again."""

        return self.site(name) is None and any(
            record.connection_ref == self.connection_ref and normalized_hostname(record.domain) == name
            for record in records_of(CaddyRouteRecord)
        )


@projected
def front_doors() -> dict[str, FrontDoor]:
    """Each server whose Caddy takes its sites from a repository a project
    has HQ update, by its machine's name: none where no such repository holds
    a folder of a machine HQ logs in to, so an install without one is offered nothing."""

    planned = {name for names in owners().values() for name in names}
    index = machines_index()
    through = {
        index.resolve(row.endpoint) or host_of(row.endpoint): row.connection_ref
        for row in connection_rows()
        if row.provider in LOGS_IN
    }
    found: dict[str, FrontDoor] = {}
    for name, repository in sorted(repositories().items()):
        if repository_key(name) not in planned:
            continue
        for door in repository.record.front_doors or ():
            ref = through.get(door["server"])
            if ref is None or door["server"] in found:
                continue
            sites = tuple(Site(**site) for site in door["sites"])
            found[door["server"]] = FrontDoor(
                door["server"], ref, name, door["tree"], repository.record.read_at, tuple(door["snippets"]), sites
            )
    return found


def door_of(name: str) -> FrontDoor | None:
    """The server a repository's line has serve ``name``, None where none does."""

    return next((door for door in front_doors().values() if door.site(name) is not None), None)


def answer_for(name: str, door: FrontDoor) -> str:
    """The address HQ is to have ``name`` resolve to so ``door`` serves it: ""
    where it does already, where another tool answers for it, or where HQ
    writes no names beside it, in the domain it is in."""

    index = machines_index()
    declared = {
        normalized_hostname(each.spec.get("domain")): str(each.spec.get("answer", ""))
        for each in enabled_resources()
        if each.kind == REWRITE.kind
    }
    domain = name.partition(".")[2]
    if not any(each.partition(".")[2] == domain for each in declared):
        return ""
    held = declared.get(name)
    if held is not None and index.resolve(held) == door.server:
        return ""
    if held is None and any(normalized_hostname(each.domain) == name for each in records_of(RewriteRecord)):
        return ""
    there = Counter(answer for answer in declared.values() if index.resolve(answer) == door.server)
    if there:
        return there.most_common(1)[0][0]
    return next(
        (host_of(row.endpoint) for row in connection_rows() if row.connection_ref == door.connection_ref),
        "",
    )


# What a publish acts on, by its kind.
ROUTE_KIND = CADDY_ROUTE_KIND
NAME_KIND = REWRITE.kind
