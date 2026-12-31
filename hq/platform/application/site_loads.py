"""Loading a server's Caddy files from its folder in git: as a sweep reads that
it moved (``folders_moved``), as a person has it update (``LOAD``), and, where
what changed waits for one, as they approve it (``APPROVE``)."""

from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Final

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.provider_adapters.github import REPOSITORY
lazy from hq.platform.core.attribution import hqs_own, own_operation

from .approval_subjects import Change, every_call
from .caddy_files import READ, contents, held_to
from .checks import Need
from .command_fields import Describe
from .command_target import Addressed
from .effects import Effect
from .integration_specs import CapabilitySpec
from .projection import projected
from .reading_due import owe, own
from .record_errors import HostRefusal, worded
from .references import Kind
from .resource_operations import (
    OperationAsked,
    OperationCommand,
    acting_for,
    asked_fields,
    enqueue,
    queue_carried,
)
from .security import Capability, Principal, held_now
from .site_publish import (
    REVIEW,
    WORKFLOW,
    SiteChange,
    able,
    ask_publish,
    asked_whole,
    capabilities as publishing,
    carry_on_waiting,
    end_settled,
    publish_input,
    route_of,
)
from .site_servers import (
    GIT_HOSTS,
    LOADABLE,
    SHARED,
    Behind,
    SiteServer,
    folder_of,
    site_servers,
    status_of,
)
lazy from . import sequences
lazy from .automation_heads import setup_of
lazy from .cadence import ask
lazy from .capabilities import Consented, command_spec
lazy from .capability_policy import permit
lazy from .instance_rows import handed, ref
lazy from .sequence_steps import Flow

# What a load hands on: the setup's instance it goes with, by name.
WITHIN: Final = "within"
# Beside that, of a load HQ asks for again: when a person approved what it loads.
LET_AT: Final = "let_at"
# The capability that has a server load what its repository holds.
LOAD: Final = "service.sites.apply"
# The capability that lets the servers of a repository load a Caddyfile that changed, or a list of sites that lost one.
APPROVE: Final = "service.caddyfile.approve"
NONE_WAITS: Final = "No server of that repository is waiting for its Caddy files."


def loading(server: SiteServer) -> SiteChange:
    """``server`` brought to what git holds."""

    return SiteChange(folder_of(server.name), server)


@dataclass(frozen=True, slots=True)
class ApproveCaddyfileCommand(OperationCommand):
    """The changed Caddy files the servers of a repository wait to load, by their content."""

    repository: Annotated[
        str,
        Field(pattern=REPOSITORY, max_length=140, title="Repository"),
        Describe("As owner/name.", api="The repository that holds them."),
    ] = field(kw_only=True)
    caddyfiles: Annotated[
        str,
        READ,
        Describe(
            api="Each server's changed Caddy files you read, by the name in its publish's `status.waits_for`, "
            "sorted, with a space between two. Any other is refused, naming those that wait."
        ),
    ] = field(kw_only=True)


def letting(server: str, caddyfiles: str) -> QuerySet[OperationRequest]:
    """The work under way that has ``server`` load the ``caddyfiles`` it waited for, approved."""

    asks = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH, state__in=UNENDED)
    return asks.filter(hosts__host=server, input__approved=caddyfiles)


@projected
def waiting(repository: str) -> tuple[Any, ...]:
    """The change each server of ``repository`` waits to have approved: the one
    judged last there, whose difference is the whole of what an approval loads.
    Their one approval is asked under the last of them, and the others follow it."""

    spec, servers, found = sequences.named(WORKFLOW), site_servers(), dict[str, Any]()
    waits = [each for each in (spec.now().values() if spec is not None else ()) if each.waits_for]
    for each in sorted(waits, key=lambda each: each.work.completed_at or timezone.now()):
        server = servers.get(each.names["server"])
        if server is not None and server.repository == repository and not letting(server.name, each.waits_for).exists():
            found.pop(server.name, None)
            found[server.name] = each
    return tuple(found.values())


def waits_of(waits: Iterable[Any]) -> list[str]:
    """Each that ``waits``, as its server and the content of its Caddy files."""

    return sorted(f"{each.names['server']} {each.waits_for}" for each in waits)


def _by_itself(waits: tuple[Any, ...]) -> bool:
    return setup_of(waits[0].names["repository"]) is None


# One that goes with a setup is approved there alone (``setup_sites``).
BY_ITSELF: Final = Need("caddyfile-by-itself", _by_itself, worded("It is approved with the setup its commit brings"))


def folders_moved(kinds: Iterable[str], *, principal: Principal) -> None:
    """Compare what each server holds with git once a sweep read either, and
    have it load what git holds where that is due (``Behind.again``): each
    change that is unfinished again, else its folder, as HQ, once for each
    time it was asked before. One due later has the server read again then."""

    if not {SERVER_KIND, *(host.reading for host in GIT_HOSTS)}.intersection(kinds):
        return
    for server in site_servers().values():
        end_settled(server)
        behind = Behind.of(server)
        if behind.due and not carry_on_waiting(server):
            _bring(behind, principal)
        elif server.answers and server.caddy is not None and server.caddy.installed == server.files:
            carry_on_waiting(server, loaded=True)
        elif behind.again is not None and not behind.due:
            owe(own((SERVER_KIND,)), behind.again)


def load_approved(
    server: SiteServer, caddyfile: str, *, asked: OperationRequest, within: str = "", let_at: str = ""
) -> OperationRequest:
    """Have ``server`` load its folder with the Caddy files approved in
    ``asked``, as who asked and approved that, once for it: a step of the instance ``within`` too, by name.
    ``let_at`` is when they were approved, where that was before ``asked``'s own work."""

    load, acting = loading(server), acting_for(asked)
    permit(command_spec(APPROVE), held_now(acting))
    with own_operation(asked, operation=LOAD, principal=acting):
        route = route_of(load.names, acting)
    given, once = publish_input(load.names, approved=caddyfile), f"load:{asked.pk}:{server.name}"
    return queue_carried(
        route,
        OperationRequest.Action.PUBLISH,
        asked=asked,
        once=once,
        carries={**given},
        flow=replace(load.flow, hands={key: value for key, value in ((WITHIN, within), (LET_AT, let_at)) if value}),
    )


def _bring(behind: Behind, principal: Principal) -> None:
    last = behind.last
    if last and last.state == OperationRequest.State.FAILED and (let := (last.input or {}).get("approved")):
        # What was read stays read: the receiver loads that alone.
        with suppress(HostRefusal), transaction.atomic():
            let_at = str(handed(last).get(LET_AT) or last.created_at.isoformat())
            load_approved(behind.server, let, asked=last, let_at=let_at)
            return
    load = loading(behind.server)
    given = publish_input(load.names)
    # A commit goes as one: while its setup waits, the server says what it would load, which is approved with that.
    if setup_of(behind.server.repository) is not None:
        given["compares"] = True
    with hqs_own(LOAD):
        route = route_of(load.names, principal)
        fields = asked_fields(principal, reason="", generation=route.generation, **given)
        once = f"load:{behind.last.pk if behind.last else behind.server.name}"
        enqueue(OperationRequest.Action.PUBLISH, lambda: (route, fields), once=once, flow=load.flow)
    ask()


def files_moved(work: OperationRequest, of: str = "") -> tuple[dict[str, str], dict[str, str]]:
    """Its server's files as they stand and as loading what ``work`` waits for would
    leave them, each by its name after whose it is, ``of``: the shared one where either has it."""

    changes = status_of(work).changes
    before: Mapping[str, Any] = (changes.was if changes else None) or {}
    after: Mapping[str, Any] = changes.now if changes else {}
    held = {"caddyfile": "Caddyfile", "shared": SHARED, "sites": "sites.caddy"}
    if not (before.get("shared") or after.get("shared")):
        del held["shared"]
    was, now = ({f"{of}{name}": each.get(file, "") for file, name in held.items()} for each in (before, after))
    return was, now


def approving(command: ApproveCaddyfileCommand | None, current: tuple[Any, ...]) -> Change:
    names, waits = current[-1].names, waits_of(current)
    if command is not None:
        held_to(command.caddyfiles, waits)
    before, after, unknown = dict[str, str](), dict[str, str](), list[str]()
    works = {each.names["server"]: each.work for each in current}
    for server in (servers := sorted(works)):
        named, on = (f"{server} ", f" on {server}") if len(servers) > 1 else ("", "")
        was, now = files_moved(works[server], named)
        before, after = before | was, after | now
        if not any(was.values()):
            unknown.append(f"The running files{on} aren't in git, so the new ones are shown in full.")
    return Change(
        kind=Kind.MACHINE,
        key=names["server"],
        before=before,
        after=after,
        label=" · ".join((names["repository"], *map(folder_of, servers))),
        warnings=tuple(unknown),
        read={"servers": get_text_list(servers, "and"), "caddyfiles": contents(waits)},
        again=True,
        flow=Flow(WORKFLOW, names["hostname"]),
    )


@transaction.atomic
def approve_caddyfile(
    _command: ApproveCaddyfileCommand, *, consented: Consented, current: tuple[Any, ...]
) -> OperationAsked:
    """Have each server load the Caddy files that were read, and what waited on them."""

    *others, last = [(able(site_servers()[each.names["server"]]), each) for each in current]
    names, given, flow = asked_whole(last[1].work)
    asked = ask_publish(
        names, flow, consented=consented, approved=last[1].waits_for, was=given["was"], now=given["now"]
    )
    first = OperationRequest.objects.select_related("instance").get(pk=asked["operation"]["id"])
    for server, each in others:
        load_approved(server, each.waits_for, asked=first, within=ref(first.instance) if first.instance else "")
    return asked


@dataclass(frozen=True, slots=True)
class LoadSitesCommand(OperationCommand):
    """A server to bring to what its folder in git holds."""

    server: Annotated[
        str, Field(max_length=100, title="Server"), Describe(api="The machine that loads it, by its name in HQ.")
    ] = field(kw_only=True)


def _asked_server(named: Mapping[str, Any]) -> SiteServer | None:
    return site_servers().get(str(named.get("server")))


@transaction.atomic
def load_sites(command: LoadSitesCommand, *, consented: Consented, current: SiteServer) -> OperationAsked:
    """Have the server load what git holds now, where that waits for no one."""

    load = loading(able(current))
    return ask_publish(load.names, load.flow, consented=consented)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        *publishing(),
        CapabilitySpec(
            APPROVE,
            "Approve a repository's changed Caddy files for its servers to load.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            ApproveCaddyfileCommand,
            approve_caddyfile,
            addressed=Addressed(
                find=lambda named: waiting(str(named.get("repository"))) or None,
                missing=NONE_WAITS,
                by=("repository",),
            ),
            needs=(BY_ITSELF,),
            change=approving,
            waits=every_call,
            label="Approve Caddy files",
            verb="Approve",
            variants=((REVIEW, "Review"),),
            wants="have servers load changed Caddy files",
            approves=True,
            execution_notes=(
                "Each server loads those alone: one changed or removed since waits again. Every site that waits on them follows.",
            ),
            tools=("github_app", "forgejo", "ssh"),
        ),
        CapabilitySpec(
            LOAD,
            "Load a server's Caddy files from git.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            LoadSitesCommand,
            load_sites,
            addressed=Addressed(
                find=_asked_server, missing="No repository has a folder for that server.", by=("server",)
            ),
            needs=(LOADABLE,),
            waits=every_call,
            label="Update a server from git",
            verb="Update from git",
            wants="update a server from git",
            execution_notes=(
                "The server reads its folder for itself and asks each of its sites once Caddy has it.",
                "A changed Caddyfile, and a site changed or removed, waits for an operator to approve it.",
            ),
            tools=("github_app", "forgejo", "ssh"),
        ),
    )
