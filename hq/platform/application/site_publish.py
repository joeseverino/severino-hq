"""Publishing a site: one line of a server's file in git, put there or taken
out, and the name that leads to it.

The one command (``PUBLISH``) is every way in: the form, a service's Change and
Remove, a run's Undo and an agent's call. The controller commits, merges and
has the server serve it in one action (``controller/providers/caddy_publish.go``),
and what HQ does beside that follows here once the server applied it: the
name of a site it serves is written, and that of one it no longer does goes.
A change git holds and its server has yet to apply is asked again whole
(``site_servers.unfinished``), and a server otherwise behind what git holds
(``Behind``) is brought there by the same action, with nothing to change first."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from functools import partial
from typing import Annotated, Any, Final, cast

from django.db import transaction
from django.utils import timezone
from pydantic import Field, StringConstraints

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.names import FULL_HOSTNAME_PATTERN, HOSTNAME_LENGTH, normalized_hostname
from hq.domains.control_plane.observations.caddy import SERVER_KIND, CaddySite
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.provider_adapters.caddy import NOTE, SITE_UPSTREAM, SNIPPET, PublishInput
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.core.attribution import hqs_own, own_operation

from .approval_subjects import Change, Declaration, every_call
from .command_fields import Checked, Describe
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
    carry_on,
    declare_one,
    enqueue,
    queue_carried,
    request_step,
)
from .security import Capability, Principal
from .site_servers import (
    LOAD,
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
    served_by,
    server_of,
    site_servers,
    status_of,
    text_of,
    unfinished,
    waiting_on,
)
lazy from . import sequences
lazy from .cadence import ask
lazy from .capabilities import Consented, consent
lazy from .doors import is_hq
lazy from .entity_links import entity_link
lazy from .infrastructure import enabled_resources, save_carried
lazy from .instance_rows import REFUSED, WAITS, Carried, Move, Place, Weighed, carried, go_on, named_by, open_rows
lazy from .sequence_steps import Flow

# The workflow each is a step of (``site_flow``), by its name.
WORKFLOW: Final = "site"
PUBLISH: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.PUBLISH]
# Its presses beside the form's own, by the words each says.
CHANGE, UNDO, AGAIN, RETRY, REVIEW = "change", "undo", "again", "retry", "review"
# The capability that takes a site away.
REMOVE: Final = "service.remove"
# The capability that lets a server load a Caddyfile that changed.
APPROVE: Final = "service.caddyfile.approve"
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


# What a phone's keyboard writes for the plain marks a note is kept in.
_PLAINLY: Final = str.maketrans("\u2018\u2019\u201c\u201d\u2013\u2014", "''\"\"--", "")


def _plainly(note: object) -> object:
    return note.translate(_PLAINLY).replace("\u2026", "...") if isinstance(note, str) else note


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
        Describe("The port on that server it forwards to.", examples=("8080",)),
    ]
    server: ServerName = ""
    snippet: Annotated[
        str | None,
        Field(max_length=40, pattern=SNIPPET, title="Who can open it"),
        Describe(
            api="The snippet of the server's Caddyfile that serves it: `app` forwards it as it is, and `signed_in`, "
            "where the server has it, asks for sign-in first. Null keeps the one it has, and is `app` for a name "
            "nothing serves yet, or the one snippet its server has. One it lacks is refused with the ones it has.",
        ),
    ] = None
    note: Annotated[
        str | None,
        Field(max_length=200, pattern=NOTE, title="Note"),
        Checked(_plainly, mode="before"),
        Describe(
            "Kept above its line in git. Plain letters, digits and marks, without {, |, } or ~.",
            api="Null keeps the note there, and empty removes it.",
        ),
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
        raise RecordNotFound("No repository holds a folder of that server. Name one of those listed.", details=may)
    if command.server:
        return servers[command.server]
    if (server := server_of(name)) is not None:
        return server
    if len(servers) != 1:
        raise RecordNotFound("No server serves that name yet. Name the one that is to, of those listed.", details=may)
    return next(iter(servers.values()))


def _able(server: SiteServer) -> SiteServer:
    """``server``, refused where what is asked of it now would fail."""

    if (stopped := server.stopped) is not None:
        reason, told = stopped
        raise PolicyError(reason.value.first, details={server.name: [told or reason.value.title]})
    return server


def planned(command: PublishCommand | RemoveSiteCommand) -> SiteChange:
    """What ``command`` would write, or why it cannot be written."""

    name = normalized_hostname(command.hostname)
    server = _able(_server(command, name))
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
            raise RecordNotFound(
                "No line of its server's file serves that name. Name one of those listed.", details=served
            )
        return SiteChange(name, server, was, dns=Resolves(dns.was, "") if named else NOWHERE, named=named)
    if (taken := served_by(name, but=server)) is not None:
        machine, at = taken
        raise PolicyError(
            "That name is served already. Change it where that is, or try again in a moment if it was just removed.",
            details={"server": [machine], "changed_in": [at]},
        )
    only = server.snippets[0] if len(server.snippets) == 1 else PLAIN
    snippet = command.snippet or (was["snippet"] if was else only)
    if snippet not in server.snippets:
        raise RecordNotFound(
            "That server's Caddyfile has no snippet of that name. Name one of those listed.",
            details={"snippets": [*server.snippets]},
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

    row, spec = open_rows().get(WORKFLOW, {}).get(name), sequences.named(WORKFLOW)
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
    for work in waiting_on(publish.server):
        # The change asked now takes the place of one that waits for another.
        if work.instance is not None and work.instance.key == publish.name and work.input["now"] != publish.now:
            go_on(work, {REFUSED: "Another change of that name was asked since."})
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


def _input(
    names: Mapping[str, str], *, approved: str = "", was: CaddySite | None = None, now: CaddySite | None = None
) -> PublishInput:
    """What the controller is asked to change in git before the server is
    brought to it, whole, so nothing it writes is read from a record since."""

    return PublishInput(repository=names["repository"], server=names["server"], was=was, now=now, approved=approved)


def site_answers(operation: OperationRequest) -> dict[str, Any]:
    """Once a publish ended, read again what it changed. Once its server
    applied what git holds, have each name lead where it is served, and ask
    again for each change that waited on that. The name it was to settle is
    ``left`` where it was moved to since. One its server has yet to apply
    waits for that, however it ended, until git is read holding something else (``_settled``)."""

    if operation.completed_at is None:
        return {}
    names = named_by(operation)
    ask(reads=(ROUTE_KIND, SERVER_KIND))
    ask(reads=(REPOSITORY_KIND,), subject=names["repository"])
    server, said = site_servers().get(names["server"]), status_of(operation)
    if not said.applied:
        if said.put_back or operation.state == OperationRequest.State.CANCELLED:
            return {}
        return {WAITS: "Waits for approval of its Caddyfile" if said.waits_for else "Waits for HQ to try again"}
    if server is None:
        return {}
    left = _moved_since(names, server)
    named = _named(operation, {**names, "answer": "", "name": ""} if left else names, server)
    _go_on(server, loaded=True)
    return {"names": [str(each.pk) for each in named], "left": left}


def _moved_since(names: Mapping[str, str], server: SiteServer) -> str:
    """Where the name a change was to settle leads, once that is not the
    change's to touch: one it takes away leads to another server, or one it
    writes is neither where the change saw it nor where it is to be."""

    found = resolves(names["hostname"], server)
    its = (found.now,) if names["name"] else (names["led"], names["answer"] or found.was)
    return "" if found.was in ("", *its) else found.was


def _named(operation: OperationRequest, names: Mapping[str, str], server: SiteServer) -> list[OperationRequest]:
    """The work that writes the name of each site of ``server`` that answered
    and has none, where HQ writes names in its domain, and of the one
    ``operation`` put there, or that takes away the name of the one it took out."""

    answered = status_of(operation).answered
    writes = {
        each.name: found.now
        for each in (answered.sites if answered else ())
        if (each.answers or each.untrusted) and not (found := resolves(each.name, server)).was
    }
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


def waiting(server: str) -> Any:
    """The change its approval is asked under where ``server`` waits for one,
    None where it waits for none: the one judged last, whose difference is
    the whole of what an approval loads. The others follow it (``_go_on``)."""

    spec = sequences.named(WORKFLOW)
    each_open = spec.now().values() if spec is not None else ()
    waits = (each for each in each_open if each.waits_for and each.names["server"] == server)
    return max(waits, key=lambda each: each.work.completed_at or timezone.now(), default=None)


def waits_on(named: Mapping[str, Any]) -> OperationRequest | None:
    """The work that waits for the Caddyfile ``named`` names by its server and content."""

    waits = waiting(str(named.get("server")))
    return waits.work if waits is not None and waits.waits_for == named.get("caddyfile") else None


def _whole(work: OperationRequest, *, approved: str = "") -> tuple[Mapping[str, str], PublishInput, Flow]:
    """What ``work`` was asked for, to be asked again: what its workflow names, its input and its workflow."""

    names, asked = named_by(work), cast(PublishInput, work.input)
    given = _input(names, was=asked["was"], now=asked["now"], approved=approved or asked["approved"])
    return names, given, Flow(WORKFLOW, names["hostname"], carried(work.instance) if work.instance else None)


def _go_on(server: SiteServer, *, loaded: bool = False) -> bool:
    """Ask again for each change of ``server`` that is unfinished, as who
    asked for it, and, once it ``loaded`` its folder, for each load someone
    asked that waits: whether there was any."""

    works = unfinished(server)
    if loaded:
        theirs = (each for each in waiting_on(server) if not is_hq(each.requested_actor, each.requested_interface))
        works += tuple(each for each in theirs if each.instance is not None and each.instance.key == server.name)
    for work in works:
        carry_on(work, _again)
    return bool(works)


def _again(work: OperationRequest) -> dict[str, str]:
    names, given, flow = _whole(work)
    acting, once = acting_for(work), f"again:{work.pk}"
    with own_operation(work, operation=PUBLISH, principal=acting):
        route = _route(names, acting, given["now"])
    again = queue_carried(route, OperationRequest.Action.PUBLISH, asked=work, once=once, carries={**given}, flow=flow)
    return {"again": str(again.pk)}


def folders_moved(kinds: Iterable[str], *, principal: Principal) -> None:
    """Compare what each server holds with git once a sweep read either, and
    have it load what git holds where that is due (``Behind.again``): each
    change that is unfinished again, else its folder, as HQ, once for each
    time it was asked before."""

    if not {REPOSITORY_KIND, SERVER_KIND}.intersection(kinds):
        return
    for server in site_servers().values():
        _settled(server)
        behind = Behind.of(server)
        if behind.due and not _go_on(server):
            _bring(behind, principal)
        elif server.answers and server.caddy is not None and server.caddy.installed == server.files:
            _go_on(server, loaded=True)


def _settled(server: SiteServer) -> None:
    """End the wait of each change git was read since holding something else for."""

    for work in waiting_on(server):
        key, now = work.instance.key if work.instance is not None else "", (work.input or {}).get("now")
        read = work.completed_at and server.files_at and server.files_at > work.completed_at
        if read and key != server.name and server.site(key) != now:
            go_on(work, {REFUSED: "Git holds something else for it."})


def _bring(behind: Behind, principal: Principal) -> None:
    load = SiteChange(behind.server.name, behind.server)
    with hqs_own(LOAD):
        route = _route(load.names, principal)
        fields = asked_fields(principal, reason="", generation=route.generation, **_input(load.names))
        once = f"load:{behind.last.pk if behind.last else ''}"
        enqueue(OperationRequest.Action.PUBLISH, lambda: (route, fields), once=once, flow=load.flow)
    ask()


def approving(command: ApproveCaddyfileCommand | None, current: OperationRequest) -> Change:
    names, changes = named_by(current), status_of(current).changes
    before: Mapping[str, Any] = (changes.was if changes else None) or {}
    unknown = () if before else ("No commit holds the files this server serves now, so each is shown whole.",)
    after: Mapping[str, Any] = changes.now if changes else {}
    return Change(
        kind=Kind.MACHINE,
        key=names["server"],
        before={"Caddyfile": before.get("caddyfile", ""), "sites.caddy": before.get("sites", "")},
        after={"Caddyfile": after.get("caddyfile", ""), "sites.caddy": after.get("sites", "")},
        label=f"{names['repository']} · {folder_of(names['server'])}",
        warnings=unknown,
        again=True,
        flow=Flow(WORKFLOW, names["hostname"]),
    )


@transaction.atomic
def approve_caddyfile(
    command: ApproveCaddyfileCommand, *, consented: Consented, current: OperationRequest
) -> OperationAsked:
    """Have the server load the Caddyfile that was read, and what waited on it."""

    if (server := site_servers().get(command.server)) is not None:
        _able(server)
    names, given, flow = _whole(current, approved=command.caddyfile)
    return _asked(names, flow, consented=consented, approved=given["approved"], was=given["was"], now=given["now"])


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

    load = SiteChange(_able(current).name, current)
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
                "Wait for an operator to approve the server's Caddyfile where that changed too.",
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
