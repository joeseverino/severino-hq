"""Publishing a site: one line of a server's file in git, put there or taken
out, and the name that leads to it.

The one command (``PUBLISH``) is every way in: the form, a service's Change and
Remove, a run's Undo and an agent's call. The controller commits, merges and
has the server serve it in one action (``controller/providers/caddy_publish.go``),
and what HQ does beside that follows it here: the name is written once the
site answers, and goes before the site does."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Annotated, Any, Final

from django.db import transaction
from django.db.models import QuerySet
from pydantic import Field, StringConstraints

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.names import FULL_HOSTNAME_PATTERN, HOSTNAME_LENGTH, normalized_hostname
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.provider_adapters.caddy import (
    NOTE,
    SITE_UPSTREAM,
    SNIPPET,
    CaddyPublishChange,
    PublishInput,
)
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.core.attribution import hqs_own, own_operation

from .approval_subjects import Change, Declaration, every_call
from .command_fields import Describe
from .command_target import Addressed
from .effects import Effect
from .front_doors import NAME_KIND, PLAIN, ROUTE_KIND, FrontDoor, Site, answer_for, door_of, front_doors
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
lazy from . import sequences
lazy from .cadence import ask
lazy from .capabilities import Consented, consent
lazy from .entity_links import entity_link
lazy from .infrastructure import enabled_resources, save_carried
lazy from .instance_rows import Carried, Move, Place, named_by
lazy from .labels import short_commit
lazy from .sequence_steps import Flow
lazy from .site_work import Publishing

# The workflow each is a step of (``site_flow``), by its name.
WORKFLOW: Final = "site"
PUBLISH: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.PUBLISH]
# Its presses beside the form's own, by the words each says.
CHANGE, UNDO, AGAIN = "change", "undo", "again"
# The capability that takes a site away.
REMOVE: Final = "service.remove"
# The capability that lets a server load a Caddyfile that changed.
APPROVE: Final = "service.caddyfile.approve"
# The capability that has a server load what its repository holds.
LOAD: Final = "service.sites.apply"


type SiteName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=HOSTNAME_LENGTH, pattern=FULL_HOSTNAME_PATTERN),
    Field(title="Hostname"),
    Describe("The name it answers at.", examples=("app.example.com",)),
]
type SiteServer = Annotated[
    str,
    Field(max_length=100, title="Server"),
    Describe(
        "The machine whose Caddy serves it.",
        api="By its name in HQ. Empty takes the server that serves the name now, or the only one there is.",
    ),
]


@dataclass(frozen=True, slots=True)
class RemoveSiteCommand:
    """One name its server's Caddy is to serve no more."""

    hostname: SiteName
    server: SiteServer = ""


@dataclass(frozen=True, slots=True)
class PublishCommand:
    """One name, and where its server's Caddy forwards it."""

    hostname: SiteName
    upstream: Annotated[
        str,
        Field(max_length=120, pattern=SITE_UPSTREAM, title="Port"),
        Describe(
            "The port on that server it forwards to.",
            api="Or `container:port`, where that server's Caddy runs in a container beside it.",
        ),
    ]
    server: SiteServer = ""
    snippet: Annotated[
        str,
        Field(max_length=40, pattern=SNIPPET, title="Snippet"),
        Describe(
            "The snippet of the server's Caddyfile that serves it.",
            api="`app` forwards it as it is; `signed_in`, where the server has it, asks for sign-in first.",
        ),
    ] = PLAIN
    note: Annotated[
        str,
        Field(max_length=200, pattern=NOTE, title="Note"),
        Describe("Kept above its line in git.", api="Empty removes the note there."),
    ] = ""


@dataclass(frozen=True, slots=True)
class Publish:
    """A call worked out: the server, its site as it stands and as it would,
    and the address its name is to have, "" where HQ writes none. With neither
    site it brings the server to what git holds, and is named by its machine."""

    name: str
    door: FrontDoor
    was: Site | None
    now: Site | None
    answer: str = ""

    @property
    def change(self) -> CaddyPublishChange | None:
        return "put" if self.now else "remove" if self.was else None

    @property
    def named(self) -> str:
        """The record of the name a removal takes away first, by its key; "" for none."""

        return next(
            (
                each.key
                for each in enabled_resources()
                if self.change == "remove"
                and each.kind == NAME_KIND
                and normalized_hostname(each.spec.get("domain")) == self.name
            ),
            "",
        )

    def written(self, site: Site | None) -> dict[str, str]:
        """``site`` as the server's file holds it, by that file's name."""

        return {self.door.file: f"{site.text}\n" if site else ""}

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
        """All of it, as its workflow carries it, so each step after reads what was asked."""

        return {
            "hostname": self.name,
            "server": self.door.server,
            "connection_ref": self.door.connection_ref,
            "repository": self.door.repository,
            "was": self.was.text if self.was else "",
            "now": self.now.text if self.now else "",
            "answer": self.answer,
            "name": self.named,
        }

    @property
    def flow(self) -> Flow:
        move = Move(what=self.name, before=self.was.line if self.was else "", after=self.now.line if self.now else "")
        server = entity_link("machine", self.door.server)
        on = (Place(name=server.label, url=server.url),)
        return Flow(WORKFLOW, self.name, Carried(names=self.names, moves=(move,), on=on))


def _server(command: PublishCommand | RemoveSiteCommand, name: str) -> FrontDoor:
    doors = front_doors()
    if not doors or (command.server and command.server not in doors):
        raise RecordNotFound("No repository holds a folder of that server.")
    if command.server:
        return doors[command.server]
    if (door := door_of(name)) is not None:
        return door
    if len(doors) != 1:
        raise PolicyError("Name the server that serves it.")
    return next(iter(doors.values()))


def planned(command: PublishCommand | RemoveSiteCommand) -> Publish:
    """What ``command`` would write, or why it cannot be written."""

    name = normalized_hostname(command.hostname)
    door = _server(command, name)
    was = door.site(name)
    if isinstance(command, RemoveSiteCommand):
        if was is None:
            raise RecordNotFound("No line of its server's file serves that name.")
        return Publish(name, door, was, None)
    if (elsewhere := door_of(name)) is not None and elsewhere.server != door.server:
        raise PolicyError("Another server serves that name. Remove it there first.")
    if door.serves_apart(name):
        raise PolicyError("That server's Caddyfile serves that name already.")
    if command.snippet not in door.snippets:
        raise RecordNotFound("That server's Caddyfile has no snippet of that name.")
    now = Site(name, command.snippet, command.upstream, command.note.strip())
    return Publish(name, door, was, now, answer_for(name, door))


def _change(command: PublishCommand | RemoveSiteCommand | None, _current: object) -> Change | None:
    if command is None:
        return None
    publish = planned(command)
    return Change(
        kind=Kind.SERVICE,
        key=publish.name,
        before=publish.written(publish.was),
        after=publish.written(publish.now),
        label=f"{publish.door.repository} · {publish.door.file}",
        declares=(publish.declares,),
        flow=publish.flow,
    )


@transaction.atomic
def publish_site(command: PublishCommand | RemoveSiteCommand, *, consented: Consented) -> OperationAsked:
    """Take the name away, where a removal has one HQ wrote, else have the
    controller change the line and the server serve it."""

    publish = planned(command)
    if publish.named:
        held = ManagedResource.objects.get(key=publish.named)
        return request_step(held, OperationRequest.Action.DELETE, consented=consented, flow=publish.flow)
    return _asked(publish.names, publish.change, publish.flow, consented=consented)


def _asked(
    names: Mapping[str, str],
    change: CaddyPublishChange | None,
    flow: Flow,
    *,
    consented: Consented,
    approved: str = "",
) -> OperationAsked:
    return request_step(
        _route(names, consent(consented).principal),
        OperationRequest.Action.PUBLISH,
        consented=consented,
        flow=flow,
        carries={**_input(names, change, approved=approved)},
    )


def _spec(names: Mapping[str, str], site: Site | None) -> dict[str, Any]:
    return {
        "connection_ref": names["connection_ref"],
        "domain": names["hostname"],
        "upstream": site.upstream if site else "",
    }


def _route(names: Mapping[str, str], acting: Principal) -> ManagedResource:
    """The record a publish acts on while it runs, which goes as it ends (``ProviderSpec.ends_with``)."""

    spec = _spec(names, Site.read(names["now"]))
    return declare_one(ROUTE_KIND, spec, partial(save_carried, principal=acting))[0]


def _asked_of(server: str) -> QuerySet[OperationRequest]:
    """Each publish asked of ``server``, newest first."""

    asked = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH, input__server=server)
    return asked.order_by("-created_at")


def last_served(server: str) -> str:
    """The commit ``server`` last served, "" for one HQ never had serve any."""

    served = _asked_of(server).filter(result__status__served__commit__gt="").first()
    return str(served.result["status"]["served"]["commit"]) if served is not None else ""


def _input(names: Mapping[str, str], change: CaddyPublishChange | None, *, approved: str = "") -> PublishInput:
    """What the controller is asked to change in git before the server is brought to it, None for nothing."""

    now = Site.read(names["now"])
    return PublishInput(
        repository=names["repository"],
        server=names["server"],
        change=change,
        snippet=now.snippet if now else PLAIN,
        note=now.note if now else "",
        approved=approved,
        served=last_served(names["server"]),
    )


def _goes_on(asked: OperationRequest, change: CaddyPublishChange | None, *, once: str) -> OperationRequest:
    """The publish that follows ``asked`` in its instance, once for ``once``, as who asked for that."""

    names, acting = named_by(asked), acting_for(asked)
    with own_operation(asked, operation=PUBLISH, principal=acting):
        route = _route(names, acting)
    return queue_carried(
        route,
        OperationRequest.Action.PUBLISH,
        asked=asked,
        once=once,
        carries={**_input(names, change)},
        flow=Flow(WORKFLOW, names["hostname"]),
    )


def name_gone(operation: OperationRequest) -> dict[str, Any]:
    """Once the name went, take the site it led to out of git."""

    if operation.state != OperationRequest.State.SUCCEEDED:
        return {}
    return {"publish": str(_goes_on(operation, "remove", once=f"publish:{operation.pk}").pk)}


def site_answers(operation: OperationRequest) -> dict[str, Any]:
    """Once a publish ended, read again what it changed. Once its server is at
    what git holds, ask for each other site that waited on that, and write
    the name of the one it put there."""

    if operation.completed_at is None:
        return {}
    names = named_by(operation)
    ask(reads=(ROUTE_KIND,))
    ask(reads=(REPOSITORY_KIND,), subject=names.get("repository", ""))
    if operation.state != OperationRequest.State.SUCCEEDED:
        return {}
    ask_again((names["connection_ref"],))
    if not names["answer"]:
        return {}
    acting = acting_for(operation)
    spec = {"domain": names["hostname"], "answer": names["answer"]}
    with own_operation(operation, operation=PUBLISH, principal=acting):
        name = declare_one(NAME_KIND, spec, partial(save_carried, principal=acting))[0]
    queued = queue_carried(
        name,
        OperationRequest.Action.RECONCILE,
        asked=operation,
        once=f"name:{operation.pk}",
        flow=Flow(WORKFLOW, names["hostname"]),
    )
    return {"name": str(queued.pk)}


@dataclass(frozen=True, slots=True)
class ApproveCaddyfileCommand(OperationCommand):
    """A changed Caddyfile a server waits to load, by the commit that holds it."""

    server: Annotated[
        str, Field(max_length=100, title="Server"), Describe("The machine that waits, by its name in HQ.")
    ] = field(kw_only=True)
    commit: Annotated[
        str, Field(pattern=r"^[0-9a-f]{40}$", title="Commit"), Describe("The commit whose Caddyfile you read.")
    ] = field(kw_only=True)


def _waiting() -> tuple[Publishing, ...]:
    """What waits for a Caddyfile to be approved."""

    spec = sequences.named(WORKFLOW)
    return tuple(each for each in spec.now().values() if each.waits_for) if spec is not None else ()


def _waits(named: Mapping[str, Any]) -> Publishing | None:
    """What waits for the Caddyfile ``named`` names by its server and commit."""

    wanted = (named.get("server"), named.get("commit"))
    return next((each for each in _waiting() if (each.names["server"], each.waits_for) == wanted), None)


def ask_again(connections: Iterable[str]) -> bool:
    """Ask each server reached through ``connections`` whose Caddyfile waits
    again, with no approval, and say whether any waited: once it holds what
    git does, however that came there, its wait is over."""

    waits = [each for each in _waiting() if each.names["connection_ref"] in connections]
    for each in waits:
        if each.work is not None:
            _goes_on(each.work, None, once=f"again:{each.work.pk}")
    return bool(waits)


def folders_moved(kinds: Iterable[str], *, principal: Principal) -> None:
    """Bring each server to what git holds, as HQ, ``principal``, once a sweep
    stored a folder of it that is not the one the server last ruled on: once
    for each, so one it refused is asked again only when it moves again. A
    server never asked is a person's to load first."""

    if REPOSITORY_KIND not in kinds:
        return
    for door in front_doors().values():
        asked = _asked_of(door.server)
        last, ruled = asked.first(), asked.filter(result__status__folder__gt="").first()
        if last is None or ruled is None or last.completed_at is None:
            continue
        # A folder read before the last ask began is one the server has read past.
        read_since = door.read_at is not None and door.read_at > (last.claimed_at or last.created_at)
        if ruled.result["status"]["folder"] == door.tree or not read_since or ask_again((door.connection_ref,)):
            continue
        with hqs_own(LOAD):
            _loaded_by_hq(Publish(door.server, door, None, None), principal, once=f"{WORKFLOW}:{ruled.pk}:{door.tree}")
        ask()


def _loaded_by_hq(load: Publish, principal: Principal, *, once: str) -> None:
    route = _route(load.names, principal)
    fields = asked_fields(principal, reason="", generation=route.generation, **_input(load.names, None))
    enqueue(OperationRequest.Action.PUBLISH, lambda: (route, fields), once=once, flow=load.flow)


def approving(command: ApproveCaddyfileCommand | None, current: Publishing) -> Change:
    was, now = current.caddyfile
    return Change(
        kind=Kind.MACHINE,
        key=current.names["server"],
        before={"Caddyfile": was},
        after={"Caddyfile": now},
        label=f"{current.names['repository']} at {short_commit(current.waits_for)}",
        again=True,
        flow=Flow(WORKFLOW, current.names["hostname"]),
    )


@transaction.atomic
def approve_caddyfile(command: ApproveCaddyfileCommand, *, consented: Consented, current: Publishing) -> OperationAsked:
    """Bring the server to the commit whose Caddyfile was read, the site that waited on it included."""

    flow = Flow(WORKFLOW, current.names["hostname"])
    return _asked(current.names, None, flow, consented=consented, approved=command.commit)


@dataclass(frozen=True, slots=True)
class LoadSitesCommand(OperationCommand):
    """A server to bring to what its folder in git holds."""

    server: Annotated[
        str, Field(max_length=100, title="Server"), Describe("The machine that loads it, by its name in HQ.")
    ] = field(kw_only=True)


def _door(named: Mapping[str, Any]) -> FrontDoor | None:
    return front_doors().get(str(named.get("server")))


@transaction.atomic
def load_sites(command: LoadSitesCommand, *, consented: Consented, current: FrontDoor) -> OperationAsked:
    """Have the server load what git holds now, where its Caddyfile waits for no one."""

    load = Publish(current.server, current, None, None)
    return _asked(load.names, None, load.flow, consented=consented)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            PUBLISH,
            "Serve a name on a machine whose Caddy takes its sites from a repository.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            PublishCommand,
            publish_site,
            change=_change,
            waits=every_call,
            subject_resource="services",
            label="Publish a service",
            verb="Publish",
            variants=((CHANGE, "Change"), (UNDO, "Undo"), (AGAIN, "Publish again")),
            wants="publish a service",
            execution_notes=(
                "Change the name's one line in the server's file, commit it, open a pull request and merge it at once.",
                "Have the server load it and ask each of its sites. One that stops answering puts the change back.",
                "Write its name in AdGuard Home once it answers, where HQ writes names in its domain.",
                "Undo sends the lines as they were.",
            ),
            tools=("github_app", "ssh", "adguard"),
        ),
        CapabilitySpec(
            REMOVE,
            "Stop serving a name on a machine whose Caddy takes its sites from a repository.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            RemoveSiteCommand,
            publish_site,
            change=_change,
            waits=every_call,
            subject_resource="services",
            label="Remove a service",
            verb="Remove",
            variants=((UNDO, "Undo"), (AGAIN, "Remove again")),
            wants="remove a service",
            execution_notes=(
                "Take its name out of AdGuard Home first, where HQ wrote it there.",
                "Take its line out of the server's file, merge that at once and have the server load it.",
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
            addressed=Addressed(find=_waits, missing="No server waits for that commit.", by=("server", "commit")),
            change=approving,
            waits=every_call,
            label="Approve a Caddyfile",
            verb="Approve",
            wants="have a server load a changed Caddyfile",
            approves=True,
            execution_notes=("The server loads that commit alone, and only while it heads the default branch.",),
            tools=("github_app", "ssh"),
        ),
        CapabilitySpec(
            LOAD,
            "Have a server load the Caddy files its repository holds.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            LoadSitesCommand,
            load_sites,
            addressed=Addressed(find=_door, missing="No repository holds a folder of that server.", by=("server",)),
            waits=every_call,
            label="Load a server's sites",
            verb="Load sites",
            wants="have a server load its sites",
            execution_notes=(
                "The server reads its folder for itself and asks each of its sites once Caddy has it.",
                "A Caddyfile it has not served waits for an operator to approve its commit.",
            ),
            tools=("github_app", "ssh"),
        ),
    )
