"""Publishing a site: one line of a server's file in git, put there or taken
out, and the name that leads to it.

The one command (``PUBLISH``) is every way in: the form, a service's Change and
Remove, a run's Undo and an agent's call. The controller commits, merges and
has the server serve it in one action (``controller/providers/caddy_publish.go``),
and what HQ does beside that follows here once the server applied it: the
name of a site it serves is written, and that of one it no longer does goes.
A server that is behind what git holds (``site_servers.Behind``) is brought
there by the same action, with nothing to change first."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Final, cast

from django.db import transaction
from pydantic import Field, StringConstraints

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.names import FULL_HOSTNAME_PATTERN, HOSTNAME_LENGTH, normalized_hostname
from hq.domains.control_plane.observations.caddy import CaddySite
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.provider_adapters.caddy import (
    NOTE,
    SITE_UPSTREAM,
    SNIPPET,
    CaddyServed,
    PublishInput,
)
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.core.attribution import hqs_own, own_operation

from .approval_subjects import Change, Declaration, every_call
from .command_fields import Describe
from .command_target import Addressed
from .effects import Effect
from .integration_specs import CapabilitySpec
from .record_errors import PolicyError, RecordNotFound
from .references import Kind
from .resource_operations import (
    ACTION_CAPABILITY,
    OperationAsked,
    OperationCommand,
    acting_for,
    asked_fields,
    declare_one,
    enqueue,
    queue_carried,
    request_step,
)
from .security import Capability, Principal
from .site_servers import (
    NAME_KIND,
    NOWHERE,
    PLAIN,
    ROUTE_KIND,
    Behind,
    Resolves,
    SiteServer,
    folder_of,
    line_of,
    resolves,
    server_of,
    site_servers,
    status_of,
    text_of,
)
lazy from . import reading_due, sequences
lazy from .cadence import ask
lazy from .capabilities import Consented, consent
lazy from .entity_links import entity_link
lazy from .infrastructure import enabled_resources, save_carried
lazy from .instance_rows import Carried, Move, Place, Weighed, named_by, open_row
lazy from .sequence_steps import Flow

if TYPE_CHECKING:
    from .site_flow import Publishing

# The workflow each is a step of (``site_flow``), by its name.
WORKFLOW: Final = "site"
PUBLISH: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.PUBLISH]
# Its presses beside the form's own, by the words each says.
CHANGE, UNDO, AGAIN, RETRY, REVIEW = "change", "undo", "again", "retry", "review"
# The capability that takes a site away.
REMOVE: Final = "service.remove"
# The capability that lets a server load a Caddyfile that changed.
APPROVE: Final = "service.caddyfile.approve"
# The capability that has a server load what its repository holds.
LOAD: Final = "service.sites.apply"
NONE_WAITS: Final = (
    "No server waits for that Caddyfile. Its server's workflow, among `sequences`, names the one that waits."
)


type SiteName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=HOSTNAME_LENGTH, pattern=FULL_HOSTNAME_PATTERN),
    Field(title="Hostname"),
    Describe("The name it answers at.", examples=("app.example.com",)),
]
type ServerName = Annotated[
    str,
    Field(max_length=100, title="Server"),
    Describe(
        "The machine whose Caddy serves it.",
        api="By its name in HQ. Empty takes the server that serves the name now, or the only one there is.",
    ),
]


type Undoes = Annotated[
    str,
    Field(pattern=r"^([0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})?$", title="Undoes"),
    Describe(
        "The publish it takes back.",
        api="By its `operation.id`. The name then leads where it did before that publish. Empty for none.",
    ),
]


@dataclass(frozen=True, slots=True)
class RemoveSiteCommand:
    """One name its server's Caddy is to serve no more."""

    hostname: SiteName
    server: ServerName = ""
    undoes: Undoes = ""


@dataclass(frozen=True, slots=True)
class PublishCommand:
    """One name, and where its server's Caddy forwards it."""

    hostname: SiteName
    upstream: Annotated[
        str,
        Field(max_length=120, pattern=SITE_UPSTREAM, title="Port"),
        Describe("The port on that server it forwards to."),
    ]
    server: ServerName = ""
    snippet: Annotated[
        str | None,
        Field(max_length=40, pattern=SNIPPET, title="Snippet"),
        Describe(
            "The snippet of the server's Caddyfile that serves it.",
            api="`app` forwards it as it is; `signed_in`, where the server has it, asks for sign-in first. Null keeps "
            "the one it has, and is `app` for a name nothing serves yet.",
        ),
    ] = None
    note: Annotated[
        str | None,
        Field(max_length=200, pattern=NOTE, title="Note"),
        Describe("Kept above its line in git.", api="Null keeps the note there, and empty removes it."),
    ] = None
    undoes: Undoes = ""


@dataclass(frozen=True, slots=True)
class SiteChange:
    """A call worked out: the server, its site as it stands and as it would,
    and its name's way there. With neither site it brings the server to what
    git holds, and is named by its machine."""

    name: str
    server: SiteServer
    was: CaddySite | None = None
    now: CaddySite | None = None
    dns: Resolves = NOWHERE
    # The record of the name a removal takes away last, by its key; "" for none.
    named: str = ""

    def written(self, site: CaddySite | None, leads: str) -> dict[str, str]:
        """``site`` as the server's file holds it, by that file's name, and where its name ``leads``."""

        return {self.server.file: f"{text_of(site)}\n" if site else "", "DNS name": leads}

    @property
    def declares(self) -> Declaration:
        """The route it acts on, as it was and would be, which says whether
        it moves a name of HQ's own and whether its connection may write."""

        was, now = (_spec(self.names, site) for site in (self.was, self.now))
        return Declaration(
            spec=now,
            kind=ROUTE_KIND,
            was=ManagedResource(kind=ROUTE_KIND, spec=was) if self.was else None,
            gone=self.now is None,
            anchors=True,
        )

    @property
    def names(self) -> dict[str, str]:
        """What each step after reads of it, as its workflow carries it."""

        return {
            "hostname": self.name,
            "server": self.server.name,
            "connection_ref": self.server.connection_ref,
            "repository": self.server.repository,
            "led": self.dns.was,
            "answer": self.dns.writes,
            "name": self.named,
        }

    @property
    def flow(self) -> Flow:
        move = Move(what=self.name, before=line_of(self.was), after=line_of(self.now))
        server = entity_link("machine", self.server.name)
        on = (Place(name=server.label, url=server.url),)
        name = (Weighed(label="DNS name", said=self.dns.moves, because=self.dns.unwritten),) if self.dns.moves else ()
        return Flow(WORKFLOW, self.name, Carried(names=self.names, moves=(move,), on=on, weighed=name))


def _server(command: PublishCommand | RemoveSiteCommand, name: str) -> SiteServer:
    servers = site_servers()
    may = {"servers": [*servers]}
    if not servers or (command.server and command.server not in servers):
        raise RecordNotFound("No repository holds a folder of that server.", details=may)
    if command.server:
        return servers[command.server]
    if (server := server_of(name)) is not None:
        return server
    if len(servers) != 1:
        raise PolicyError("Name the server that serves it.", details=may)
    return next(iter(servers.values()))


def planned(command: PublishCommand | RemoveSiteCommand) -> SiteChange:
    """What ``command`` would write, or why it cannot be written."""

    name = normalized_hostname(command.hostname)
    server = _server(command, name)
    if server.problem:
        raise PolicyError(
            "Its server's file in git could not be read. Settle that first.", details={server.file: [server.problem]}
        )
    _alone(name)
    was, dns = server.site(name), resolves(name, server)
    if led := _led(command.undoes, name):
        dns = Resolves(dns.was, led)
    if isinstance(command, RemoveSiteCommand):
        if led:
            return SiteChange(name, server, was, dns=dns)
        held = (
            each.key
            for each in enabled_resources()
            if each.kind == NAME_KIND and normalized_hostname(each.spec.get("domain")) == name
        )
        named = next(held, "") if dns.was and dns.was == dns.now else ""
        if was is None and not named:
            served = {"names": [site["name"] for site in server.sites]}
            raise RecordNotFound("No line of its server's file serves that name.", details=served)
        return SiteChange(name, server, was, dns=Resolves(dns.was, "") if named else NOWHERE, named=named)
    if (elsewhere := server_of(name)) is not None and elsewhere.name != server.name:
        raise PolicyError(
            "Another server serves that name. Remove it there first.",
            details={"server": [elsewhere.name], "command": [REMOVE]},
        )
    if server.serves_apart(name):
        raise PolicyError(
            "That server's Caddyfile serves that name already. Change it there, in git.",
            details={"repository": [server.repository], "folder": [folder_of(server.name)]},
        )
    snippet = command.snippet or (was["snippet"] if was else PLAIN)
    if snippet not in server.snippets:
        raise RecordNotFound(
            "That server's Caddyfile has no snippet of that name.", details={"snippets": [*server.snippets]}
        )
    note = command.note if command.note is not None else was["note"] if was else ""
    now = CaddySite(name=name, snippet=snippet, upstream=command.upstream, note=note.strip())
    return SiteChange(name, server, was, now, dns)


def _led(undoes: str, name: str) -> str:
    """Where ``name`` led before the publish ``undoes`` moved it; "" where that moved none."""

    if not undoes:
        return ""
    work = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH, pk=undoes).first()
    names = named_by(work) if work is not None else {}
    if names.get("hostname") != name:
        raise RecordNotFound("No publish of that name has that id.")
    return names["led"] if names["answer"] else ""


def _alone(name: str) -> None:
    """Refuse a change of ``name`` while another of it is not over: each names
    what it replaces, which the one before it has yet to settle."""

    row, spec = open_row(WORKFLOW, name), sequences.named(WORKFLOW)
    if row is not None and row.runs and spec is not None:
        way = spec.live(row)
        first = {"change": [way.about], "stands": [way.said], "workflow": [spec.url(row)]}
        raise PolicyError("Another change of that name is not over. Ask again once it is.", details=first)


def _change(
    makes: Callable[..., PublishCommand | RemoveSiteCommand],
    command: PublishCommand | RemoveSiteCommand | None,
    named: object,
) -> Change | None:
    """What ``command`` changes. A press not made yet says it of the site it
    names, so one that could not be changed whatever is asked is refused as it is drawn."""

    if command is None:
        said = {each: value for each, value in cast(Mapping[str, str], named).items() if each in _ASKED}
        if not said.get("hostname"):
            return None
        command = makes(**said)
    return changing(command)


def changing(command: PublishCommand | RemoveSiteCommand) -> Change:
    publish = planned(command)
    return Change(
        kind=Kind.SERVICE,
        key=publish.name,
        before=publish.written(publish.was, publish.dns.was),
        after=publish.written(publish.now, publish.dns.said),
        label=f"{publish.server.repository} · {publish.server.file}",
        declares=(publish.declares,),
        flow=publish.flow,
    )


# What a press names of its command.
_ASKED: Final = frozenset(each.name for each in fields(PublishCommand))


@transaction.atomic
def publish_site(command: PublishCommand | RemoveSiteCommand, *, consented: Consented) -> OperationAsked:
    """Have the controller change the line and the server serve it."""

    publish = planned(command)
    return _asked(publish.names, publish.flow, consented=consented, was=publish.was, now=publish.now)


def _asked(
    names: Mapping[str, str], flow: Flow, *, consented: Consented, approved: str = "", **sites: CaddySite | None
) -> OperationAsked:
    return request_step(
        _route(names, consent(consented).principal, sites.get("now")),
        OperationRequest.Action.PUBLISH,
        consented=consented,
        flow=flow,
        carries={**_input(names, approved=approved, **sites)},
    )


def _spec(names: Mapping[str, str], site: CaddySite | None) -> dict[str, Any]:
    return {
        "connection_ref": names["connection_ref"],
        "domain": names["hostname"],
        "upstream": site["upstream"] if site else "",
    }


def _route(names: Mapping[str, str], acting: Principal, site: CaddySite | None = None) -> ManagedResource:
    """The record a publish acts on while it runs, which goes as it ends (``ProviderSpec.ends_with``)."""

    return declare_one(ROUTE_KIND, _spec(names, site), partial(save_carried, principal=acting))[0]


def _served(server: SiteServer | None) -> CaddyServed | None:
    return Behind.of(server).served if server is not None else None


def _input(
    names: Mapping[str, str], *, approved: str = "", was: CaddySite | None = None, now: CaddySite | None = None
) -> PublishInput:
    """What the controller is asked to change in git before the server is
    brought to it, whole, so nothing it writes is read from a record since."""

    served = _served(site_servers().get(names["server"]))
    return PublishInput(
        repository=names["repository"],
        server=names["server"],
        was=was,
        now=now,
        approved=approved,
        served=served.commit if served else "",
    )


def site_answers(operation: OperationRequest) -> dict[str, Any]:
    """Once a publish ended, read again what it changed. Once its server
    applied what git holds, ask for each change that waited on that, and have
    each name lead where it is served; one left behind is asked again later."""

    if operation.completed_at is None:
        return {}
    names, served = named_by(operation), status_of(operation).served
    ask(reads=(ROUTE_KIND,))
    ask(reads=(REPOSITORY_KIND,), subject=names["repository"])
    server = site_servers().get(names["server"])
    if operation.state != OperationRequest.State.SUCCEEDED or served is None:
        if server is not None and (at := Behind.of(server).again) is not None:
            reading_due.owe(reading_due.of(REPOSITORY_KIND, (server.repository,)), at)
        return {}
    _go_on(_waiting(names["server"]))
    return {"names": [str(each.pk) for each in _named(operation, names, server, served)]}


def _named(
    operation: OperationRequest, names: Mapping[str, str], server: SiteServer | None, served: CaddyServed
) -> list[OperationRequest]:
    """The work that writes the name of each site ``served`` that has none,
    where HQ writes names in its domain, and of the one ``operation`` put
    there, or that takes away the name of the one it took out."""

    writes = {name: found.now for name in served.names if server and not (found := resolves(name, server)).was}
    if names["answer"]:
        writes[names["hostname"]] = names["answer"]
    acting, flow = acting_for(operation), Flow(WORKFLOW, names["hostname"])
    with own_operation(operation, operation=PUBLISH, principal=acting):
        save = partial(save_carried, principal=acting)
        records = [
            (declare_one(NAME_KIND, {"domain": name, "answer": answer}, save)[0], OperationRequest.Action.RECONCILE)
            for name, answer in writes.items()
            if answer
        ]
    gone = ManagedResource.objects.filter(key=names["name"]) if names["name"] else ()
    records += [(each, OperationRequest.Action.DELETE) for each in gone]
    return [
        queue_carried(record, action, asked=operation, once=f"name:{operation.pk}:{record.pk}", flow=flow)
        for record, action in records
    ]


@dataclass(frozen=True, slots=True)
class ApproveCaddyfileCommand(OperationCommand):
    """A changed Caddyfile a server waits to load, by its content."""

    server: Annotated[
        str, Field(max_length=100, title="Server"), Describe("The machine that waits, by its name in HQ.")
    ] = field(kw_only=True)
    caddyfile: Annotated[
        str,
        Field(pattern=r"^[0-9a-f]{40}$", title="Caddyfile"),
        Describe("The Caddyfile you read, by its git blob."),
    ] = field(kw_only=True)


def _waiting(server: object) -> tuple[Publishing, ...]:
    """What waits for ``server``'s Caddyfile to be approved, the first asked first."""

    spec = sequences.named(WORKFLOW)
    each_open = spec.now().values() if spec is not None else ()
    return tuple(each for each in each_open if each.waits_for and each.names["server"] == server)


def waits_on(named: Mapping[str, Any]) -> Publishing | None:
    """What waits first for the Caddyfile ``named`` names by its server and content."""

    waits = _waiting(named.get("server"))
    return next((each for each in waits if each.waits_for == named.get("caddyfile")), None)


def waits_with(publishing: Publishing) -> Publishing | None:
    """What was asked before ``publishing`` and waits for the same server, whose
    one approval lets both through; None where it is the first."""

    first = next(iter(_waiting(publishing.names["server"])), publishing)
    return first if first.filed.key != publishing.filed.key else None


def _go_on(waits: Iterable[Publishing]) -> bool:
    """Ask for each of ``waits`` again, with no approval, as who asked for it: whether there was any."""

    asked = [each.work for each in waits if each.work is not None]
    for work in asked:
        names, acting = named_by(work), acting_for(work)
        with own_operation(work, operation=PUBLISH, principal=acting):
            route = _route(names, acting)
        queue_carried(
            route,
            OperationRequest.Action.PUBLISH,
            asked=work,
            once=f"again:{work.pk}",
            carries={**_input(names)},
            flow=Flow(WORKFLOW, names["hostname"]),
        )
    return bool(asked)


def folders_moved(kinds: Iterable[str], *, principal: Principal) -> None:
    """Compare each server with its folder once a sweep read either, as it
    does when a push moved the folder or a playbook changed the machine, and
    have it load what git holds where that is due (``Behind.again``)."""

    if {REPOSITORY_KIND, ROUTE_KIND}.intersection(kinds):
        for server in site_servers().values():
            if (behind := Behind.of(server)).due:
                _bring(behind, principal)


def _bring(behind: Behind, principal: Principal) -> None:
    """Ask for each change that waits on the server again, else have it load
    its folder as HQ: once for each time it was asked before."""

    server = behind.server
    if _go_on(_waiting(server.name)):
        return
    load = SiteChange(server.name, server)
    with hqs_own(LOAD):
        route = _route(load.names, principal)
        fields = asked_fields(principal, reason="", generation=route.generation, **_input(load.names))
        enqueue(OperationRequest.Action.PUBLISH, lambda: (route, fields), once=f"load:{behind.last}", flow=load.flow)
    ask()


def approving(command: ApproveCaddyfileCommand | None, current: Publishing) -> Change:
    caddyfile, names = current.status.caddyfile, current.names
    server = site_servers().get(names["server"])
    served = _served(server)
    before = served.names if served is not None else ()
    after = [site["name"] for site in server.sites] if server is not None else ()
    return Change(
        kind=Kind.MACHINE,
        key=names["server"],
        before={"Caddyfile": caddyfile.was if caddyfile else "", "Sites": "\n".join(sorted(before))},
        after={"Caddyfile": caddyfile.now if caddyfile else "", "Sites": "\n".join(sorted(after))},
        label=f"{names['repository']} · {folder_of(names['server'])}/Caddyfile",
        again=True,
        flow=Flow(WORKFLOW, names["hostname"]),
    )


@transaction.atomic
def approve_caddyfile(command: ApproveCaddyfileCommand, *, consented: Consented, current: Publishing) -> OperationAsked:
    """Have the server load the Caddyfile that was read, and what waited on it."""

    flow = Flow(WORKFLOW, current.names["hostname"])
    return _asked(current.names, flow, consented=consented, approved=command.caddyfile)


@dataclass(frozen=True, slots=True)
class LoadSitesCommand(OperationCommand):
    """A server to bring to what its folder in git holds."""

    server: Annotated[
        str, Field(max_length=100, title="Server"), Describe("The machine that loads it, by its name in HQ.")
    ] = field(kw_only=True)


def _asked_server(named: Mapping[str, Any]) -> SiteServer | None:
    return site_servers().get(str(named.get("server")))


@transaction.atomic
def load_sites(command: LoadSitesCommand, *, consented: Consented, current: SiteServer) -> OperationAsked:
    """Have the server load what git holds now, where its Caddyfile waits for no one."""

    load = SiteChange(current.name, current)
    return _asked(load.names, load.flow, consented=consented)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            PUBLISH,
            "Serve a name on a machine whose Caddy takes its sites from a repository.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            PublishCommand,
            publish_site,
            change=partial(_change, partial(PublishCommand, upstream="")),
            waits=every_call,
            subject_resource="services",
            label="Publish a site",
            verb="Publish",
            variants=((CHANGE, "Change"), (UNDO, "Undo"), (AGAIN, "Publish again"), (RETRY, "Change and try again")),
            wants="publish a site",
            execution_notes=(
                "Change the name's one line in the server's file, commit it, open a pull request and merge it at once.",
                "Have the server load it and ask each of its sites. One that stops answering puts the change back.",
                "Write its name in AdGuard Home once it answers, where HQ writes names in its domain.",
                "Say in the change the address it is to have, and the one it moves from.",
                "Undo sends the lines as they were.",
            ),
            tools=("github_app", "ssh", "adguard"),
        ),
        CapabilitySpec(
            REMOVE,
            "Stop serving a name on a machine whose Caddy takes its sites from a repository.",
            Effect.DESTRUCTIVE,
            Capability.MANAGE_INFRASTRUCTURE,
            RemoveSiteCommand,
            publish_site,
            change=partial(_change, RemoveSiteCommand),
            waits=every_call,
            subject_resource="services",
            label="Remove a site",
            verb="Remove",
            variants=((UNDO, "Undo"), (AGAIN, "Remove again")),
            wants="remove a site",
            execution_notes=(
                "Take its line out of the server's file, merge that at once and have the server load it.",
                "Take its name out of AdGuard Home last, where HQ wrote it and it leads to that server.",
            ),
            tools=("github_app", "ssh", "adguard"),
        ),
        CapabilitySpec(
            APPROVE,
            "Have a server load a Caddyfile that changed in its repository.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApproveCaddyfileCommand,
            approve_caddyfile,
            addressed=Addressed(find=waits_on, missing=NONE_WAITS, by=("server", "caddyfile")),
            change=approving,
            waits=every_call,
            label="Approve a Caddyfile",
            verb="Approve Caddyfile",
            variants=((REVIEW, "Review"),),
            wants="have a server load a changed Caddyfile",
            approves=True,
            execution_notes=(
                "The server loads that Caddyfile alone, while its folder still holds it, and every site that waits on it.",
            ),
            tools=("github_app", "ssh"),
        ),
        CapabilitySpec(
            LOAD,
            "Have a server load the Caddy files its repository holds.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            LoadSitesCommand,
            load_sites,
            addressed=Addressed(
                find=_asked_server, missing="No repository holds a folder of that server.", by=("server",)
            ),
            waits=every_call,
            label="Update a server from git",
            verb="Update from git",
            wants="update a server from git",
            execution_notes=(
                "The server reads its folder for itself and asks each of its sites once Caddy has it.",
                "A Caddyfile it has not served waits for an operator to approve it.",
            ),
            tools=("github_app", "ssh"),
        ),
    )
