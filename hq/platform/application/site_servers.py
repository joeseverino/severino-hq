"""The servers whose Caddy takes its sites from a repository, and how each
stands to it. A folder named for the machine (``reverse-proxy/<machine>/``) says
what a server is to serve, and its receiver says what it holds, each file by
the name git gives its content. HQ compares the two (``Behind``) and keeps no
copy of a site; a change to one is its line in that folder (``site_publish``)."""

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import KW_ONLY, dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Final

from django.db.models import Q, QuerySet

from hq.config.networks import is_loopback
from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest, OperationState
from hq.domains.control_plane.names import certificate_covers, in_zone, is_hostname, normalized_hostname
from hq.domains.control_plane.observations.adguard import RewriteRecord
from hq.domains.control_plane.observations.caddy import (
    SERVER_KIND,
    CaddyFault,
    CaddyFiles,
    CaddyRouteRecord,
    CaddyServerRecord,
    CaddySite,
)
from hq.domains.control_plane.observations.forgejo import REPOSITORY_KIND as FORGEJO_KIND, ForgejoRepositoryRecord
from hq.domains.control_plane.observations.git_repository import GitRepositoryRecord
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB_APP, REPOSITORY_KIND as GITHUB_KIND
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters.adguard import DEFINITION as REWRITE, family
from hq.domains.control_plane.provider_adapters.caddy import CADDY_ROUTE_KIND, CaddyPublishStatus
from hq.platform.core.audit import READ_REQUEST_AUDIT_TYPE
from hq.platform.core.models import AuditLog
from hq.platform.core.network import host_of
lazy from hq.domains.control_plane.connection_kinds import LOGS_IN

from .action_links import ActionLink, Press
from .answer_clock import reached
from .checks import Need, Reading
from .findings.model import opens
from .findings.steps import ByHand, Why
from .labels import Listed, capfirst
from .linked import Linked
from .projection import projected
from .record_errors import Sentence, worded
from .resource_operations import ACTION_CAPABILITY
from .ui import ended
from .web_addresses import web_url
lazy from .automation_heads import setup_of
lazy from .automation_verdict import changes_its_machines
lazy from .change_flow import takes_back
lazy from .connections.guides import docs_url
lazy from .connections.rows import connection_rows
lazy from .dependency_updates import owners
lazy from .derived_inputs import sites_answered
lazy from .facts import last_held, records_of, snapshots_of
lazy from .github_estate import repositories
lazy from .github_public import repository_key
lazy from .infrastructure import enabled_resources
lazy from .instance_rows import waiting
lazy from .locate import machines_index, observed_answers
lazy from .reading_due import RETRY_SOONEST, waited
lazy from .service_declarations import declared_names
lazy from .zones import zone_names

# What a publish acts on, by its kind.
ROUTE_KIND = CADDY_ROUTE_KIND
NAME_KIND = REWRITE.kind
# The snippets that forward a site as it is: with the certificate HQ installs, and
# with one from a private authority, which the server keeps.
PLAIN, PRIVATE_CA = "app", "private_ca"
# The one that asks who is there first.
SSO = "sso"
_ANYONE, SIGNED_IN = "Anyone on the network", "Signed-in users"
# Who each snippet any site may use lets in, the first the one to prefer. Any
# other is made for the sites whose lines have it, and is offered to no more.
LETS_IN = {PLAIN: _ANYONE, PRIVATE_CA: _ANYONE, SSO: SIGNED_IN}
# What a server whose load waits for a person needs, wherever that is told.
NEEDS_APPROVAL = "Caddy files need approval"
# What a server that refused the files themselves needs (``rejected``), wherever that is told.
NEEDS_COMMIT: Final = "Needs a new commit"
START = ACTION_CAPABILITY[OperationRequest.Action.START]
# The container a receiver manages (``caddyContainer`` in ``controller/edge``).
CADDY = "caddy"


def _served(_record: object) -> Reading:
    if site_servers():
        return Reading.met()
    steps = docs_url("Caddy.md", "sites-from-git")
    held = sorted(map(folder_of, folders()))
    if not held:
        return Reading.unmet(fix_url=steps)
    return Reading.unmet(
        detail=worded("No folder in reverse-proxy is named for a server HQ connects to"),
        details={"looked_for": sorted(map(folder_of, reached_through().values())), "found": held},
        fix_url=steps,
    )


# The file a server's Caddyfile may import beside its own, one for every server that does.
SHARED: Final = "shared.caddy"

# What any site is published through.
SERVED = Need("site-server", _served, "Needs a git repository with your server's sites")


def folder_of(server: str) -> str:
    """Its folder in the repository, as ``controller/providers/caddy_publish.go`` names it."""

    return f"reverse-proxy/{server}"


def file_of(server: str, file: str) -> str:
    """Where the repository holds a file of ``server``'s: in its folder, or beside each server's for the one they share."""

    return f"reverse-proxy/{file}" if file == SHARED else f"{folder_of(server)}/{file}"


def loads(names: Mapping[str, str]) -> bool:
    """Whether a publish of ``names`` brings a server to what git holds and changes nothing there: it is of
    the server's folder, by a name no site can have, since a site may be called what its server is."""

    return names.get("hostname") == folder_of(names.get("server", ""))


def line_of(site: CaddySite | None) -> str:
    return f"import {site['snippet']} {site['name']} {site['upstream']}" if site else ""


def text_of(site: CaddySite | None) -> str:
    """Its lines as the file holds them: its note directly above its own."""

    return f"# {site['note']}\n{line_of(site)}" if site and site["note"] else line_of(site)


@dataclass(frozen=True, slots=True)
class GitHost:
    """A git host servers' folders are read from: the provider a step there is
    by, the reading they come in, its name, and what its page of a branch's file, and of
    that file's commits, has between the repository's address and the branch."""

    provider: str
    reading: str
    name: str
    shows: str
    lists: str


GITHUB = GitHost(GITHUB_APP, GITHUB_KIND, "GitHub", "blob", "commits")
FORGEJO = GitHost("forgejo", FORGEJO_KIND, "Forgejo", "src/branch", "commits/branch")
GIT_HOSTS = (GITHUB, FORGEJO)


@projected
def _kept() -> dict[str, tuple[GitHost, GitRepositoryRecord]]:
    """Each repository HQ may change sites in, by its name: one a project has
    HQ update on GitHub, and the one each Forgejo connection names."""

    planned = {name for names in owners().values() for name in names}
    found: dict[str, tuple[GitHost, GitRepositoryRecord]] = {
        name: (GITHUB, held.record) for name, held in repositories().items() if repository_key(name) in planned
    }
    return found | {record.repository: (FORGEJO, record) for record in records_of(ForgejoRepositoryRecord)}


def folders() -> frozenset[str]:
    """Each server a repository holds a folder of, one HQ does not reach included."""

    return frozenset(folder["server"] for _host, held in _kept().values() for folder in held.caddy_folders or ())


def git_host(repository: str) -> GitHost:
    """The host that keeps ``repository``, GitHub for one HQ reads no more."""

    return _kept()[repository][0] if repository in _kept() else GITHUB


def _asked_since(server: SiteServer, at: datetime) -> bool:
    """Whether someone pressed Refresh on ``server``'s connection or its git host's since ``at``."""

    kept = _kept().get(server.repository)
    refs = {server.connection_ref, kept[1].connection_ref if kept else ""} - {""}
    asked = AuditLog.objects.filter(object_type=READ_REQUEST_AUDIT_TYPE, connection__in=refs, created_at__gt=at)
    return asked.exists()


def _line(server: SiteServer, fault: CaddyFault | None) -> ActionLink | None:
    """The line of the server's file in git that is why."""

    if fault is None or not (url := line_url(server.repository, server.name, fault)):
        return None
    return opens(f"Open line {fault['line']}" if fault["line"] else f"Open {fault['file']}", url)


def line_url(repository: str, server: str, fault: CaddyFault) -> str:
    """Where its host shows the line of a server's file that is why; "" for a
    fault of none, or a repository HQ reads no more."""

    if not fault["file"] or repository not in _kept():
        return ""
    host, held = _kept()[repository]
    at = f"#L{fault['line']}" if fault["line"] else ""
    return web_url(f"{held.url}/{host.shows}/{held.default_branch}/{file_of(server, fault['file'])}{at}")


def commits_link(repository: str, path: str) -> Linked | None:
    """Where its host lists the commits of a file or a folder; None for a repository HQ reads no more."""

    read = repositories().get(repository)
    ours = (each for each in records_of(ForgejoRepositoryRecord) if each.repository == repository)
    host, held = (GITHUB, read.record) if read else (FORGEJO, next(ours, None))
    url = web_url(f"{held.url}/{host.lists}/{held.default_branch}/{path}") if held else ""
    return Linked(f"Commits on {host.name}", url) if url else None


def rejecting(repository: str) -> Listed:
    """How a change to its Caddy files is turned down, and where its commits are, each leading to its pull request."""

    return Listed("To reject it, revert the commit.", commits_link(repository, "reverse-proxy"), join="spaced")


def _commit(server: SiteServer, fault: CaddyFault | None) -> ActionLink | None:
    """What changes the files a server refused: the pull request that does, else the line that is why."""

    url = pull_url(server.repository, server.name, fault)
    return opens("Open pull request", url) if url else _line(server, fault)


def pull_url(repository: str, server: str, fault: CaddyFault | None) -> str:
    """The newest open pull request HQ holds the files of that changes a server's files, the
    one that is at ``fault`` where one is; "" for none."""

    held = repositories().get(repository)
    ours = site_servers().get(server)
    shared = [SHARED] if ours and ours.files.get("shared") else []
    files = [fault["file"]] if fault and fault["file"] else ["Caddyfile", *shared, "sites.caddy"]
    paths = {file_of(server, file) for file in files}
    moves = [each for each in held.pull_requests if paths & {file.path for file in each.files or ()}] if held else []
    return web_url(max(moves, key=lambda each: each.number).url) if moves else ""


def _receiver(_server: SiteServer, _fault: CaddyFault | None) -> ActionLink | None:
    url = docs_url("Caddy.md", "installing-the-receiver")
    return opens("Open the steps", url) if url else None


def _start(server: SiteServer, _fault: CaddyFault | None) -> Press | ByHand | None:
    """Its Caddy started through the record HQ holds of it, else by hand."""

    for each in enabled_resources():
        if each.kind == CONTAINER_KIND and (each.spec.get("host"), each.spec.get("name")) == (server.name, CADDY):
            return Press(START, each.key)
    return next(iter(ByHand.on(server.name, "Start Caddy", f"docker start {CADDY}", Why.NOT_GRANTED)), None)


@dataclass(frozen=True, slots=True)
class Stands:
    """What HQ says of a server that does not serve what git holds: its
    ``title``, what else to know (``says``), what a change of it refused for
    this has its asker do ``first``, and the one thing that settles it."""

    title: str
    says: str = ""
    _: KW_ONLY
    first: Sentence = worded("")
    settles: Callable[[SiteServer, CaddyFault | None], ActionLink | Press | ByHand | None] = lambda _server, _fault: (
        None
    )


class Reason(Enum):
    """Why a server does not serve what git holds, or cannot be asked to."""

    UNREADABLE = Stands(
        "Config not readable",
        first=worded("That server's config in git can't be read. Fix the line, then try again."),
        settles=_line,
    )
    OUTDATED = Stands(
        "Receiver out of date",
        first=worded("That server's receiver is out of date. Update it first."),
        settles=_receiver,
    )
    NOT_RUNNING = Stands(
        "Caddy is not running",
        first=worded("Caddy is not running on that server. Start its container, then try again."),
        settles=_start,
    )
    # Its workflow offers the approval.
    WAITS = Stands(NEEDS_APPROVAL)
    REJECTED = Stands("Config rejected", f"{NEEDS_COMMIT}. Still running the previous config", settles=_commit)
    # What it said of itself, a missing certificate or key, which may be there the next time.
    REFUSED = Stands("Config rejected", "Still running the previous config. Retrying")
    # Its last ask ended before the server ruled on it.
    FAILED = Stands("Not loaded", "Retrying")


@dataclass(frozen=True, slots=True)
class SiteServer:
    """A server whose Caddy takes its sites from ``repository``, and the connection HQ reaches it through."""

    name: str
    connection_ref: str
    repository: str
    # Its files as git holds them, and when HQ read that.
    files: CaddyFiles
    files_at: datetime | None
    snippets: tuple[str, ...]
    sites: tuple[CaddySite, ...]
    # Why its files could not be read; None where they were.
    fault: CaddyFault | None
    # The certificate file each snippet that asks for one names (``CaddyFolder``).
    certificates: Mapping[str, str] = frozendict()
    # What its receiver last said, when, and whether it answers now; None before it ever did.
    caddy: CaddyServerRecord | None = None
    caddy_at: datetime | None = None
    answers: bool = False

    @property
    def file(self) -> str:
        return f"{folder_of(self.name)}/sites.caddy"

    @property
    def offered(self) -> tuple[str, ...]:
        """The snippets of its Caddyfile a new site may use."""

        return tuple(each for each in LETS_IN if each in self.snippets)

    def site(self, name: str) -> CaddySite | None:
        return next((site for site in self.sites if site["name"] == name), None)

    @property
    def stopped(self) -> tuple[Reason, str] | None:
        """Why nothing asked of it now would be done, and what was read of that; None where it may be."""

        if self.fault is not None:
            return Reason.UNREADABLE, self.fault["said"]
        if self.caddy is None:
            return None
        elsewhere = git_host(self.repository) is not GITHUB
        if older := self.caddy.outdated or (self.caddy.outdated_elsewhere if elsewhere else ""):
            return Reason.OUTDATED, older
        return None if self.caddy.running else (Reason.NOT_RUNNING, "")


@projected
def reached_through() -> dict[str, str]:
    """The machine each connection HQ logs in through opens onto, by the
    connection: any two that open onto one machine are of one server."""

    index = machines_index()
    return {
        row.connection_ref: index.resolve(row.endpoint) or host_of(row.endpoint)
        for row in connection_rows()
        if row.provider in LOGS_IN
    }


def _routes_of(server: SiteServer) -> Iterator[CaddyRouteRecord]:
    return (each for each in records_of(CaddyRouteRecord) if reached_through().get(each.connection_ref) == server.name)


@projected
def site_servers() -> dict[str, SiteServer]:
    """Each server whose Caddy takes its sites from a repository HQ may change
    (``_kept``), by its machine's name: none where no such repository holds
    a folder of a machine HQ logs in to, so an install without one is offered nothing."""

    said = {record.connection_ref: (record, at) for at, record in last_held(CaddyServerRecord)}
    # Where several open onto a machine, the one its receiver answers.
    through = {machine: ref for ref, machine in sorted(reached_through().items(), key=lambda each: each[0] in said)}
    found: dict[str, SiteServer] = {}
    for repository, (_host, held) in sorted(_kept().items()):
        for folder in held.caddy_folders or ():
            name = folder["server"]
            if name not in through or name in found:
                continue
            ref = through[name]
            caddy, caddy_at = said.get(ref, (None, None))
            found[name] = SiteServer(
                name,
                ref,
                repository,
                folder["files"],
                held.read_at,
                tuple(folder["snippets"]),
                tuple(folder["sites"]),
                folder["fault"],
                folder.get("certificates", {}),
                caddy,
                caddy_at,
                answers=all(snapshot.answered(ref) for snapshot in snapshots_of(SERVER_KIND)),
            )
    return found


def server_of(name: str) -> SiteServer | None:
    """The server a repository's line has serve ``name``, None where none does."""

    return next((server for server in site_servers().values() if server.site(name) is not None), None)


def names_kept() -> dict[str, list[ManagedResource]]:
    """The DNS records HQ keeps of each name, one per family of answer, IPv4 first."""

    found: dict[str, list[ManagedResource]] = {}
    for each in sorted((each for each in enabled_resources() if each.kind == NAME_KIND), key=_answer_family):
        found.setdefault(normalized_hostname(each.spec.get("domain")), []).append(each)
    return found


def _answer(record: ManagedResource) -> str:
    return str(record.spec.get("answer", ""))


def _answer_family(record: ManagedResource) -> str:
    return family(_answer(record))


def leads_to(name: str) -> SiteServer | None:
    """The server a DNS record HQ keeps of ``name`` leads to, None where none does."""

    records = names_kept().get(name) if is_hostname(name) else None
    return site_servers().get(machines_index().resolve(_answer(records[0]))) if records else None


def machine_behind(server: SiteServer, name: str) -> str:
    """The machine ``server`` hands ``name`` to: itself, or another by its
    name or its address."""

    at = next(
        (host_of(each.forwards_to) for each in _routes_of(server) if normalized_hostname(each.domain) == name), ""
    )
    return server.name if not at or is_loopback(at) else machines_index().resolve(at) or at


def certified(name: str, server: SiteServer) -> bool:
    """Whether ``server`` was read holding a certificate that covers ``name``."""

    return any(each.certificate and certificate_covers(name, each.certificate.domains) for each in _routes_of(server))


def managed(name: str) -> bool:
    """Whether a certificate HQ manages covers ``name``."""

    return bool(declared_names().covering(name))


def served_by(name: str, *, but: SiteServer) -> tuple[str, str] | None:
    """The server that serves ``name`` and where that is changed, of every
    text a line of ``but``'s file may not repeat: another server's lines, and
    the Caddyfile of any, its own among them. None where nothing serves it."""

    other = server_of(name)
    if other is not None and other.name != but.name:
        return other.name, f"{other.repository} · {other.file}"
    for record in records_of(CaddyRouteRecord):
        its = site_servers().get(reached_through().get(record.connection_ref, ""))
        if normalized_hostname(record.domain) != name or (its is not None and its.site(name) is not None):
            continue
        return (its.name, f"{its.repository} · {folder_of(its.name)}/Caddyfile") if its else (record.connection_ref, "")
    return None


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

    def moves(self, name: str) -> str:
        """What becomes of ``name``, in words."""

        if self.unwritten:
            return f"{name} is not managed"
        if self.now:
            return led(name, self.now) + (f", was {self.was}" if self.was not in ("", self.now) else "")
        return f"{name} is removed" if self.was else ""


def led(name: str, address: str) -> str:
    """``name`` and where it leads."""

    return f"{name} at {address}"


NOWHERE = Resolves("", "")


def _writes(name: str, kept: Mapping[str, object]) -> bool:
    """Whether HQ may write ``name``: an AdGuard Home lets it, and the name is
    beside one HQ has ``kept`` in its domain, or is the first it keeps and in
    no domain it reads from another provider."""

    if not any(row.provider in REWRITE.connection_providers and row.manages for row in connection_rows()):
        return False
    beside = {each.partition(".")[2] for each in kept}
    return name.partition(".")[2] in beside if beside else not any(in_zone(name, zone) for zone in zone_names())


def resolves(name: str, server: SiteServer) -> Resolves:
    """Where ``name`` leads, and where it is to so ``server`` serves it. HQ
    writes a name only where it may (``_writes``), and never over one that only
    AdGuard Home holds or one of another family, which is another record."""

    index = machines_index()
    declared = {each: [*map(_answer, records)] for each, records in names_kept().items()}
    live = {normalized_hostname(each.domain): each.answer for each in records_of(RewriteRecord)}
    domain, answers = name.partition(".")[2], declared.get(name, [live[name]] if name in live else [])
    # An exception (A, AAAA) leads nowhere of its own.
    answers = [answer for answer in answers if answer != family(answer)]
    # Where it has two answers, the one that leads elsewhere is what is to change.
    elsewhere = [answer for answer in answers if index.resolve(answer) != server.name]
    if answers and not elsewhere:
        return Resolves(answers[0], answers[0])
    held = elsewhere[0] if elsewhere else ""
    there = Counter(answer for each in declared.values() for answer in each if index.resolve(answer) == server.name)
    endpoints = {row.connection_ref: host_of(row.endpoint) for row in connection_rows()}
    here = there.most_common(1)[0][0] if there else endpoints.get(server.connection_ref, "")
    if name in live and name not in declared:
        return Resolves(held, "", f"AdGuard Home has {name} at {held}, set by hand. Point it to {here} there")
    if not _writes(name, declared):
        # Another DNS provider HQ reads may lead it there already, by its own record or its domain's wildcard,
        # else one it does not read, by where the name led as its server last answered for it.
        seen = observed_answers().get(name) or observed_answers().get(f"*.{domain}", ())
        seen = seen or tuple(led for site, _at, led in sites_answered() if site == name and led)
        if seen and not held and all(index.resolve(answer) == server.name for answer in seen):
            return Resolves(seen[0], seen[0])
        return Resolves(held, "", f"HQ doesn't manage DNS for {domain}, so point {name} to {here} there")
    if apart := next((answer for answer in elsewhere if family(answer) != family(here)), ""):
        return Resolves(apart, "", f"The record of {name} at {apart} is another type than {here}, so remove it first")
    return Resolves(held, here)


def leaving(name: str, server: SiteServer) -> tuple[Resolves, str]:
    """What becomes of where ``name`` leads once ``server`` serves it no more,
    and the key of the record that goes with it: one HQ keeps that leads
    there. Any other stays, and its key is ""."""

    found, records = resolves(name, server), names_kept().get(name)
    if not records or found.was != found.now:
        return Resolves(found.was, found.was), ""
    return Resolves(found.was, ""), records[0].key


def status_of(work: OperationRequest | None) -> CaddyPublishStatus:
    """What ``work``, a publish, has said so far of each step, as its lease holds it while it runs."""

    if work is None:
        return CaddyPublishStatus()
    said = work.lease.status if work.lease else (work.result or {}).get("status")
    return CaddyPublishStatus.model_validate(said or {})


def rejected(work: OperationRequest) -> bool:
    """Whether its server refused ``work`` for the files themselves, which it would again until another commit:
    it named the file that is why, or a site that answered until they loaded stopped. The
    site ``work`` is of never had, so its app may only be down."""

    said, own = status_of(work), ((work.input or {}).get("now") or {}).get("name")
    if said.refused is None or said.refused["file"] or said.answered is None:
        return said.refused is not None and bool(said.refused["file"])
    return all(site.answers or site.untrusted for site in said.answered.sites if site.name == own)


def _asks(server: SiteServer) -> QuerySet[OperationRequest]:
    return OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH, hosts__host=server.name)


def waiting_on(server: SiteServer) -> tuple[OperationRequest, ...]:
    """Each ask of ``server`` that waits to go on (``instance_rows.waits``), the first asked first."""

    return tuple(waiting(_asks(server)).select_related("instance", "resource").order_by("created_at"))


def unfinished(server: SiteServer) -> tuple[OperationRequest, ...]:
    """The last ask of each site whose change git holds and ``server`` has not
    applied, the first asked first: each is asked again whole once it can."""

    return tuple(
        work
        for work in waiting_on(server)
        if work.instance is not None
        and work.instance.key != folder_of(server.name)
        and server.site(work.instance.key) == (work.input or {}).get("now")
    )


# The most HQ waits between two loads that failed: each may have the server reload its Caddy and put it back.
_LATEST = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Behind:
    """How ``server`` stands to what git holds."""

    server: SiteServer
    # None for a server that serves what git holds, that HQ is about to have
    # load it, or that does not answer, which its connection says.
    reason: Reason | None = None
    told: str = ""
    # The line that is why, where one is.
    fault: CaddyFault | None = None
    # The last ask that ended, and since when they have failed.
    last: OperationRequest | None = None
    since: datetime | None = None
    # When HQ next asks it to load what git holds, by itself; None for not, or until something moves.
    again: datetime | None = None

    @classmethod
    def of(cls, server: SiteServer) -> Behind:
        if not server.answers:
            return cls(server)
        if (stopped := server.stopped) is not None:
            return cls(server, *stopped, server.fault)
        # A load someone cancelled is one that has not loaded, and waits as one that failed does.
        load = Q(instance__key=folder_of(server.name))
        unloaded = Q(state=OperationState.FAILED) | load & Q(state=OperationState.CANCELLED)
        ended_asks = _asks(server).filter(Q(state=OperationState.SUCCEEDED) | unloaded)
        last = ended_asks.select_related("instance").order_by("-completed_at").first()
        said, at = status_of(last), last.completed_at if last else None
        # Each side by the newer of its reading and what the last ask was told.
        held, holds = server.files, server.caddy.installed if server.caddy else None
        if at and said.judged and not said.put_back and (server.files_at is None or at > server.files_at):
            held = said.judged
        if at and said.applied and (server.caddy_at is None or at > server.caddy_at):
            holds = said.judged
        behind = holds != held
        if (not behind and not unfinished(server)) or _asks(server).filter(state__in=UNENDED).exists():
            return cls(server)
        if last is None or at is None:
            # Its first load, due once its receiver has said what it holds.
            return cls(server, again=server.caddy_at)
        changed = OperationRequest.objects.filter(
            changes_its_machines(), action=OperationRequest.Action.RUN, hosts__host=server.name, completed_at__gt=at
        )
        moved = said.applied or (said.judged and said.judged != held) or changed.exists()
        # What waited went as it was taken back, or the setup it was compared for did, so the server's own load is what waits now.
        by_itself = (last.input or {}).get("compares") and setup_of(server.repository) is None
        if moved or by_itself or takes_back(last):
            return cls(server, last=last, again=at)
        if said.waits_for:
            return cls(server, Reason.WAITS, last=last)
        failed = _asks(server).filter(unloaded)
        if (
            stood := _asks(server).filter(state=OperationState.SUCCEEDED).order_by("-completed_at").first()
        ) is not None:
            failed = failed.filter(completed_at__gt=stood.completed_at)
        since = failed.order_by("completed_at").values_list("completed_at", flat=True).first() or at
        refused = Reason.REJECTED if rejected(last) else Reason.REFUSED if said.refused else Reason.FAILED
        again = at if _asked_since(server, at) else waited(at, since, RETRY_SOONEST, _LATEST)
        return cls(
            server,
            refused if behind else None,
            said.refused["said"] if said.refused else str((last.result or {}).get("message") or ""),
            said.refused,
            last,
            since,
            None if refused is Reason.REJECTED else again,
        )

    @property
    def said(self) -> str:
        """What was read of why, then what else its reason says."""

        return " ".join(
            ended(capfirst(each)) for each in (self.told, self.reason.value.says if self.reason else "") if each
        )

    @property
    def settles(self) -> ActionLink | Press | ByHand | None:
        """The one thing a person does about it, None for nothing."""

        return self.reason.value.settles(self.server, self.fault) if self.reason else None

    @property
    def due(self) -> bool:
        return self.again is not None and reached(self.again)


def _would_load(server: SiteServer) -> bool:
    behind = Behind.of(server)
    return behind.reason is not Reason.REJECTED or not (behind.fault and behind.fault["file"])


# A server is not asked for files it named the line of. One whose site stopped may be: its app may have as they loaded.
LOADABLE = Need("site-files-loadable", _would_load, NEEDS_COMMIT)
