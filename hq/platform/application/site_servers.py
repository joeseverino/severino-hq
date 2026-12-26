"""The servers whose Caddy takes its sites from a repository, and how each
stands to it. A folder named for the machine (``front-door/<machine>/``) says
what a server is to serve, and the server says what it serves as it loads that
(``CaddyPublishStatus.served``). HQ compares the two (``Behind``) and keeps no
copy of a site; a change to one is its line in that folder (``site_publish``)."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from django.db.models import QuerySet

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.names import normalized_hostname
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.observations.caddy import CaddyRouteRecord, CaddySite
from hq.domains.control_plane.provider_adapters.adguard import DEFINITION as REWRITE
from hq.domains.control_plane.provider_adapters.caddy import CADDY_ROUTE_KIND, CaddyPublishStatus, CaddyServed
from hq.platform.core.network import host_of
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN

from .answer_clock import reached
from .projection import projected
lazy from .automation_verdict import changes_its_machines
lazy from .connections.rows import connection_rows
lazy from .dependency_updates import owners
lazy from .facts import records_of
lazy from .github_estate import repositories
lazy from .github_public import repository_key
lazy from .infrastructure import enabled_resources
lazy from .locate import machines_index
lazy from .reading_due import RETRY_LATEST, RETRY_SOONEST, waited

# What a publish acts on, by its kind.
ROUTE_KIND = CADDY_ROUTE_KIND
NAME_KIND = REWRITE.kind
# The snippet that forwards a site as it is.
PLAIN = "app"


def folder_of(server: str) -> str:
    """Its folder in the repository, as ``controller/providers/caddy_publish.go`` names it."""

    return f"front-door/{server}"


def line_of(site: CaddySite | None) -> str:
    return f"import {site['snippet']} {site['name']} {site['upstream']}" if site else ""


def text_of(site: CaddySite | None) -> str:
    """Its lines as the file holds them: its note directly above its own."""

    return f"# {site['note']}\n{line_of(site)}" if site and site["note"] else line_of(site)


@dataclass(frozen=True, slots=True)
class SiteServer:
    """A server whose Caddy takes its sites from ``repository``, and the connection HQ reaches it through."""

    name: str
    connection_ref: str
    repository: str
    # Its folder as git names it, and when HQ read that.
    tree: str
    read_at: datetime | None
    snippets: tuple[str, ...]
    sites: tuple[CaddySite, ...]
    # Why its files could not be read, "" where they were.
    problem: str = ""

    @property
    def file(self) -> str:
        return f"{folder_of(self.name)}/sites.caddy"

    def site(self, name: str) -> CaddySite | None:
        return next((site for site in self.sites if site["name"] == name), None)

    def serves_apart(self, name: str) -> bool:
        """Whether its Caddy serves ``name`` from the text a person reviews, which no line may name again."""

        return self.site(name) is None and any(
            record.connection_ref == self.connection_ref and normalized_hostname(record.domain) == name
            for record in records_of(CaddyRouteRecord)
        )


@projected
def site_servers() -> dict[str, SiteServer]:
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
    found: dict[str, SiteServer] = {}
    for repository, held in sorted(repositories().items()):
        if repository_key(repository) not in planned:
            continue
        for folder in held.record.caddy_folders or ():
            name = folder["server"]
            if name not in through or name in found:
                continue
            found[name] = SiteServer(
                name,
                through[name],
                repository,
                folder["tree"],
                held.record.read_at,
                tuple(folder["snippets"]),
                tuple(folder["sites"]),
                folder["problem"],
            )
    return found


def server_of(name: str) -> SiteServer | None:
    """The server a repository's line has serve ``name``, None where none does."""

    return next((server for server in site_servers().values() if server.site(name) is not None), None)


@dataclass(frozen=True, slots=True)
class Resolves:
    """Where a site's name leads and where it is to: the address it has, ""
    for none, the one HQ is to give it, the same where it stands, and "" where
    HQ writes none of its kind, which ``unwritten`` says why."""

    was: str
    now: str
    unwritten: str = ""

    @property
    def writes(self) -> str:
        """The address HQ is to write, "" where it writes none."""

        return self.now if self.now != self.was else ""

    @property
    def said(self) -> str:
        return self.now or self.unwritten

    @property
    def moves(self) -> str:
        """What becomes of it, in words."""

        if self.unwritten:
            return "HQ does not write it"
        if self.now and self.was and self.now != self.was:
            return f"{self.was} to {self.now}"
        return self.now or (f"{self.was} goes with it" if self.was else "")


NOWHERE = Resolves("", "")


def resolves(name: str, server: SiteServer) -> Resolves:
    """Where ``name`` leads, and where it is to so ``server`` serves it. HQ
    writes a name only beside others it wrote in the same domain, and never
    over one that only AdGuard Home holds."""

    index = machines_index()
    declared = {
        normalized_hostname(each.spec.get("domain")): str(each.spec.get("answer", ""))
        for each in enabled_resources()
        if each.kind == NAME_KIND
    }
    live = {normalized_hostname(each.domain): each.answer for each in records_of(RewriteRecord)}
    domain, held = name.partition(".")[2], declared.get(name, live.get(name, ""))
    if held and index.resolve(held) == server.name:
        return Resolves(held, held)
    there = Counter(answer for answer in declared.values() if index.resolve(answer) == server.name)
    endpoints = {row.connection_ref: host_of(row.endpoint) for row in connection_rows()}
    here = there.most_common(1)[0][0] if there else endpoints.get(server.connection_ref, "")
    if name in live and name not in declared:
        return Resolves(held, "", f"AdGuard Home has it at {held}, which HQ does not manage. Point it at {here} there")
    if not any(each.partition(".")[2] == domain for each in declared):
        return Resolves(held, "", f"HQ writes no names in {domain}, so point it at {here} in that domain's DNS")
    return Resolves(held, here)


def status_of(work: OperationRequest | None) -> CaddyPublishStatus:
    """What ``work``, a publish, has said so far of each step, as its lease holds it while it runs."""

    if work is None:
        return CaddyPublishStatus()
    said = work.lease.status if work.lease else (work.result or {}).get("status")
    return CaddyPublishStatus.model_validate(said or {})


# How long HQ waits between two loads a server refused, at most: each reloads
# its Caddy and puts it back, where one HQ could not reach costs nothing.
_REFUSED_LATEST = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Behind:
    """How ``server`` stands to what git holds, read from what it answered
    each time it was asked to load it."""

    server: SiteServer
    # What it last applied.
    served: CaddyServed | None
    # Whether an ask has yet to end, the last that did by its id, and when the first did since it applied anything.
    asking: bool = False
    last: str = ""
    # The workflow instance that last ask is filed in, which its reason is also said of.
    filed: str = ""
    since: datetime | None = None
    # Why it does not serve what git holds, or what else is amiss; "" for nothing, or while HQ brings it there.
    why: str = ""
    # When HQ next has it load what git holds. None where nothing of HQ's own
    # is left to ask: the first load is a person's, an approval is waited
    # for, or no server could read the files.
    again: datetime | None = None

    @classmethod
    def of(cls, server: SiteServer) -> Behind:
        asks: QuerySet[OperationRequest] = OperationRequest.objects.filter(
            action=OperationRequest.Action.PUBLISH, input__server=server.name
        )
        ended = asks.filter(state__in=(OperationRequest.State.SUCCEEDED, OperationRequest.State.FAILED))
        applied = ended.filter(result__status__served__commit__gt="").order_by("-completed_at").first()
        last = ended.select_related("lease", "instance").order_by("-completed_at").first()
        asking = asks.filter(state__in=UNENDED).exists()
        found = cls(server, status_of(applied).served, asking)
        if last is not None:
            found = replace(found, last=str(last.pk), filed=last.instance.name if last.instance is not None else "")
        if server.problem:
            return replace(found, why=server.problem)
        if last is None or last.completed_at is None:
            return replace(found, why="" if asking else "It never loaded its folder")
        said, at = status_of(last), last.completed_at
        # The folder as git holds it, by the newer of HQ's reading and what the last ask found.
        tree = said.folder if said.folder and (server.read_at is None or at > server.read_at) else server.tree
        if found.served is not None and found.served.tree == tree:
            return replace(found, why=said.receiver)
        # At once where the folder moved, or a playbook changed the machine,
        # since it was last asked; else once it has waited as long as it has been behind.
        if said.folder and said.folder != tree:
            return replace(found, why=said.receiver, again=at)
        since = ended.filter(completed_at__gt=applied.completed_at) if applied is not None else ended
        began = since.order_by("completed_at").values_list("completed_at", flat=True).first() or at
        changed = OperationRequest.objects.filter(
            changes_its_machines(),
            action=OperationRequest.Action.RUN,
            hosts__host=server.name,
            completed_at__gt=at,
        )
        if changed.exists():
            again = at
        elif said.waits_for:
            again = None
        else:
            again = waited(at, began, RETRY_SOONEST, _REFUSED_LATEST if said.refused else RETRY_LATEST)
        told = str((last.result or {}).get("message") or "")
        return replace(
            found, since=began, why="Its Caddyfile waits for approval" if said.waits_for else told, again=again
        )

    @property
    def due(self) -> bool:
        return not self.asking and self.again is not None and reached(self.again)
