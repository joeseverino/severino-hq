"""Publishing a site: one line of a server's file in git, put there, changed,
its name included, or taken out, and the name that leads to it.

The one command (``PUBLISH``) is every way in: the form, a service's Change and
Remove, a run's Undo and an agent's call. The controller commits, merges and
has the server serve it in one action (``controller/providers/caddy_publish.go``),
and what HQ does beside that follows here once the server applied it: the
name of a site it serves is written, and one it no longer serves goes.
A change git holds and its server has yet to apply is asked again whole
(``site_servers.unfinished``), and a server otherwise behind what git holds
(``Behind``) is brought there by the same action, with nothing to change first."""

import re
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, fields, replace
from functools import partial
from typing import Annotated, Any, Final, cast

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.text import get_text_list
from pydantic import Field, StringConstraints

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.names import HOSTNAME_LENGTH, SITE_NAME_PATTERN, normalized_hostname
from hq.domains.control_plane.observations.caddy import SERVER_KIND, CaddySite
from hq.domains.control_plane.provider_adapters.caddy import NOTE, SITE_UPSTREAM, SNIPPET, PublishAsked
from hq.domains.control_plane.provider_adapters.github import REPOSITORY
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.core.attribution import hqs_own, own_operation

from . import readings
from .approval_subjects import Change, Declaration, every_call
from .caddy_files import READ, contents, held_to
from .change_flow import UNDO, call_off, hands, takes_back
from .checks import Need
from .command_fields import Checked, Describe
from .command_target import Addressed
from .effects import Effect
from .integration_specs import CapabilitySpec
from .reading_due import owe, own
from .reasons import Reason
from .record_errors import HostRefusal, PolicyError, RecordNotFound, worded
from .records.commands import EDIT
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
from .security import Capability, Principal, held_now
from .sequences import HeldBack, one_at_a_time
from .site_servers import (
    GIT_HOSTS,
    LETS_IN,
    LOADABLE,
    NAME_KIND,
    NEEDS_APPROVAL,
    NOWHERE,
    PLAIN,
    PRIVATE_CA,
    ROUTE_KIND,
    SERVED,
    SIGNED_IN,
    Behind,
    Resolves,
    SiteServer,
    certified,
    folder_of,
    git_host,
    leads_to,
    leaving,
    line_of,
    loads,
    machine_behind,
    managed,
    rejected,
    resolves,
    served_by,
    server_of,
    site_servers,
    status_of,
    text_of,
    unfinished,
    waiting_on,
)
from .ui import ended
lazy from . import sequences
lazy from .automation_heads import setup_of
lazy from .cadence import ask
lazy from .capabilities import Consented, command_spec, consent
lazy from .capability_policy import permit
lazy from .containers.standard import hands_out_docker
lazy from .doors import is_hq
lazy from .entity_links import entity_link
lazy from .hq_self import hq_hostnames, sign_in_hostname
lazy from .infrastructure import save_carried
lazy from .instance_rows import REFUSED, WAITS, Carried, Move, Place, Weighed, carried, go_on, handed, named_by, ref
lazy from .landings import Landing
lazy from .pins import follow
lazy from .sequence_steps import Flow
lazy from .sweep_verdict import subject_clocks
lazy from .whereabouts import holder

# What a load hands on: the setup's instance it goes with, by name.
WITHIN: Final = "within"
# Beside that, of a load HQ asks for again: when a person approved what it loads.
LET_AT: Final = "let_at"
# The workflow each is a step of (``site_flow``), by its name.
WORKFLOW: Final = "site"
# What a change calls the address its site's name leads to.
DNS_NAME = "Name points to"
PUBLISH: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.PUBLISH]
# Its presses beside the form's own, by the words each says.
CHANGE, AGAIN, RETRY, REVIEW = "change", "again", "retry", "review"
# The capability that takes a site away.
REMOVE: Final = "service.remove"
# The capability that has a server load what its repository holds.
LOAD: Final = "service.sites.apply"
# The capability that lets the servers of a repository load a Caddyfile that changed, or a list of sites that lost one.
APPROVE: Final = "service.caddyfile.approve"
NONE_WAITS: Final = "No server of that repository is waiting for its Caddy files."


type SiteName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=HOSTNAME_LENGTH, pattern=SITE_NAME_PATTERN),
    Field(title="Hostname"),
    Describe(api="The name it answers at.", examples=("app.example.com",)),
]
type ServerName = Annotated[
    str,
    Field(max_length=100, title="Server"),
    Describe(
        "The machine whose Caddy serves it.",
        api="By its name in HQ. Empty means the server serving the name now, or the only server.",
    ),
]


type Undoes = Annotated[
    str,
    Field(pattern=r"^([0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})?$", title="Undoes"),
    Describe(
        "The publish to undo.",
        api="By its `operation.id`. The name then points where it did before that publish. Empty for none.",
    ),
]


# What a phone's keyboard writes for the plain marks a note is kept in.
_PLAINLY: Final = str.maketrans("\u2018\u2019\u201c\u201d\u2013\u2014", "''\"\"--", "")


_NOTE: Final = re.compile(NOTE)
_UNKEPT: Final = Reason("site_note", "takes one line of plain letters, digits and marks, without braces, | or ~")


def _plainly(note: object) -> object:
    if not isinstance(note, str):
        return note
    plain = note.translate(_PLAINLY).replace("\u2026", "...")
    if not _NOTE.fullmatch(plain):
        raise _UNKEPT.refused()
    return plain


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
        Describe(api="The port on that server it forwards to.", examples=("8080",)),
    ]
    server: ServerName = ""
    snippet: Annotated[
        str | None,
        Field(max_length=40, pattern=SNIPPET, title="Access"),
        Describe(
            api="The snippet of the server's Caddyfile that serves it: `app` allows anyone on the network, and "
            "`sso`, where the server has it, requires sign-in. `private_ca` is `app` for a name no managed "
            "certificate covers, and HQ picks between the two. Null keeps the current access, or allows anyone "
            "for a new name. Any other snippet belongs to the site that has it.",
        ),
    ] = None
    note: Annotated[
        str | None,
        Field(max_length=200, pattern=NOTE, title="Note"),
        Checked(_plainly, mode="before"),
        Describe(
            api="Saved above its line in git, in plain letters, digits and marks, without {, |, } or ~. Null keeps the "
            "current note, and empty removes it.",
        ),
    ] = None
    undoes: Undoes = ""
    renames: Annotated[
        str,
        Field(max_length=HOSTNAME_LENGTH, pattern=rf"^(?:{SITE_NAME_PATTERN[1:-1]})?$", title="Current name"),
        Describe(
            api="The site's current name. `hostname` replaces it in its line, DNS record and pins. Empty for none.",
        ),
    ] = ""


@dataclass(frozen=True, slots=True)
class SiteChange:
    """A call worked out: the server, its site as it stands and as it would,
    and its name's way there. With neither site it brings the server to what
    git holds, and is named by its folder (``loading``)."""

    name: str
    server: SiteServer
    was: CaddySite | None = None
    now: CaddySite | None = None
    dns: Resolves = NOWHERE
    # The record of the name it takes away last, by its key; "" for none.
    named: str = ""
    # The name it gives up, and what becomes of where that leads.
    renames: str = ""
    left: Resolves = NOWHERE
    # The publish it takes back before its server applied that; None for a change of its own.
    back: HeldBack | None = None

    def written(self, site: CaddySite | None, leads: str, left: str) -> dict[str, str]:
        """``site`` as the server's file holds it, by that file's name, who it
        lets in, which its line says only to a reader of its Caddyfile, and
        where its name ``leads``, as the one it gives up does (``left``).
        One HQ writes none of is a person's to move (``warnings``)."""

        lets_in = {"Access": LETS_IN.get(site["snippet"], site["snippet"])} if site and self.now else {}
        named = {} if self.dns.unwritten or not leads else {DNS_NAME: leads}
        gives_up = {self._old: left} if self.renames and not self.left.unwritten else {}
        return {self.server.file: f"{text_of(site)}\n" if site else "", **lets_in, **named, **gives_up}

    @property
    def _old(self) -> str:
        return f"{self.renames} points to"

    @property
    def _behind(self) -> str:
        return machine_behind(self.server, self.renames or self.name)

    def _hands_out_docker(self, port: str) -> bool:
        app = holder(self._behind, port)
        return bool(app) and hands_out_docker(self._behind, app)

    @property
    def warnings(self) -> tuple[str, ...]:
        """What it is known to end in that its lines do not say."""

        found = [ended(way.unwritten) for way in (self.dns, self.left) if way.unwritten]
        if self.now and (self.was is None or self.renames) and not certified(self.name, self.server):
            file = self.server.certificates.get(self.now["snippet"], "")
            if "{args[0]}" in file:
                found.append(
                    f"No certificate found on {self.server.name} for {self.name}, so "
                    "Caddy rejects the site until the file exists."
                )
            elif file and not managed(self.name):
                found.append(f"No managed certificate covers {self.name}, so browsers will reject it.")
        if self.now and LETS_IN.get(self.now["snippet"]) != SIGNED_IN and self._hands_out_docker(self.now["upstream"]):
            found.append(f"Anyone who opens it can control Docker on {self._behind}, unless it asks them to sign in.")
        if self.left.now and self.left.now == resolves(self.renames, self.server).now:
            found.append(ended(f"An unmanaged DNS record still points {self.renames} to {self.server.name}"))
        return tuple(found)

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
            "renames": self.renames,
            "back": self.left.writes if self.left.now else "",
        }

    @property
    def flow(self) -> Flow:
        if self.back is not None and (row := self.back.work.instance) is not None:
            # A step of the change it takes back, which stays what that instance is of.
            return Flow(WORKFLOW, row.key, hands=hands(self.back))
        before, after = line_of(self.was), line_of(self.now)
        if self.was and self.now and before == after:
            # Its note alone moves, which its line does not hold.
            before, after = self.was["note"], self.now["note"]
        move = Move(what=self.name, before=before, after=after)
        server = entity_link("machine", self.server.name)
        on = (Place(name=server.label, url=server.url),)
        ways = {DNS_NAME: self.dns, **({self._old: self.left} if self.left.was != self.left.now else {})}
        weighed = tuple(
            Weighed(label=label, said=way.moves, because=way.unwritten) for label, way in ways.items() if way.moves
        )
        return Flow(WORKFLOW, self.name, Carried(names=self.names, moves=(move,), on=on, weighed=weighed))


def loading(server: SiteServer) -> SiteChange:
    """``server`` brought to what git holds."""

    return SiteChange(folder_of(server.name), server)


def _server(command: PublishCommand | RemoveSiteCommand, name: str) -> SiteServer:
    servers = site_servers()
    may = {"servers": [*servers]}
    if command.server and command.server not in servers:
        raise RecordNotFound("No repository has a folder for that server. Choose a listed server.", details=may)
    if command.server:
        return servers[command.server]
    if (server := server_of(name) or leads_to(name)) is not None:
        return server
    if len(servers) != 1:
        raise RecordNotFound("No server serves that name yet. Choose a server.", details=may)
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
    given = normalized_hostname(command.renames) if isinstance(command, PublishCommand) else ""
    # The name its site has now, and that again where another takes its place.
    stands, renames = given or name, given if given != name else ""
    server = _able(_server(command, stands))
    sent = None
    if isinstance(command, PublishCommand):
        sent = CaddySite(name=name, snippet=command.snippet or "", upstream=command.upstream, note=command.note or "")
    under_way = [
        one_at_a_time(WORKFLOW, each, reverses=lambda work: (work.input or {}).get("was") == sent)
        for each in {name, stands}
    ]
    back = next(filter(None, under_way), None)
    was, undone = server.site(stands), _undone(command.undoes, stands)
    if isinstance(command, RemoveSiteCommand):
        return replace(_removal(name, server, was, undone), back=back)
    if renames:
        _gives_up(renames)
        if was is None:
            raise _unserved(server)
    taken = (server.name, f"{server.repository} · {server.file}") if renames and server.site(name) else None
    if (taken := taken or served_by(name, but=server)) is not None:
        machine, at = taken
        raise PolicyError(
            "That name is already in use.",
            details={"server": [machine], "changed_in": [at]},
        )
    snippet = _snippet(command.snippet or "", name, server, was, undone.was)
    note = command.note if command.note is not None else was["note"] if was else ""
    now, dns = (
        CaddySite(name=name, snippet=snippet, upstream=command.upstream, note=note.strip()),
        resolves(name, server),
    )
    if not renames:
        return SiteChange(name, server, was, now, Resolves(dns.was, undone.led) if undone.led else dns, back=back)
    left, named = _left(renames, server, undone)
    return SiteChange(name, server, was, now, dns, named, renames, left, back)


def _removal(name: str, server: SiteServer, was: CaddySite | None, undone: _Undone) -> SiteChange:
    _gives_up(name)
    if was is None and (taken := served_by(name, but=server)) is not None:
        machine, at = taken
        raise PolicyError(
            "That name is set by hand in the Caddyfile. Remove it there first.",
            details={"server": [machine], "changed_in": [at]},
        )
    left, named = _left(name, server, undone)
    if was is None and not named and not undone.led:
        raise _unserved(server)
    return SiteChange(name, server, was, dns=left if named or undone.led else NOWHERE, named=named)


def _unserved(server: SiteServer) -> RecordNotFound:
    served = {"names": [site["name"] for site in server.sites]}
    return RecordNotFound("That server's file doesn't serve that name. Choose a listed name.", details=served)


def stays(name: str) -> bool:
    """Whether people reach HQ, or sign in to it, at ``name``."""

    return name in (*hq_hostnames(), sign_in_hostname()) and bool(name)


def _gives_up(name: str) -> None:
    """Refuse to take away a name that ``stays``."""

    if stays(name):
        raise PolicyError("HQ uses this name. It can't be removed.")


def _snippet(asked: str, name: str, server: SiteServer, was: CaddySite | None, before: CaddySite | None) -> str:
    """The snippet that serves ``name``: its site's own, or the one it had
    ``before`` what is undone; else, of those any site may use, one that lets
    in who is ``asked`` and has a certificate for it (``LETS_IN``)."""

    its = [site["snippet"] for site in (was, before) if site]
    asked = asked or next(iter(its), "")
    if asked in its and asked in server.snippets and asked not in LETS_IN:
        return asked
    lets_in = [each for each in server.offered if not asked or LETS_IN[each] == LETS_IN.get(asked)]
    if not lets_in:
        raise RecordNotFound(
            "That server's Caddyfile has no such snippet. Choose a listed snippet.",
            details={"snippets": [*server.offered]},
        )
    if was is not None and was["name"] == name and was["snippet"] in lets_in:
        return was["snippet"]
    fits = PLAIN if managed(name) else PRIVATE_CA
    return fits if fits in lets_in else lets_in[0]


@dataclass(frozen=True, slots=True)
class _Undone:
    """What the publish a change takes back found: its site then, and where
    its name led before it moved it, "" where it moved none."""

    was: CaddySite | None = None
    led: str = ""


def _undone(undoes: str, name: str) -> _Undone:
    if not undoes:
        return _Undone()
    work = OperationRequest.objects.filter(action=OperationRequest.Action.PUBLISH, pk=undoes).first()
    names = named_by(work) if work is not None else {}
    if work is None or names.get("hostname") != name:
        raise RecordNotFound("No publish of that name with that id.")
    return _Undone((work.input or {}).get("was"), names["led"] if names["answer"] else "")


def _left(name: str, server: SiteServer, undone: _Undone) -> tuple[Resolves, str]:
    """What becomes of where ``name`` leads once its site has it no more, and
    the record that goes with it. Undone, it leads where it did before."""

    left, named = leaving(name, server)
    return (Resolves(left.was, undone.led), "") if undone.led else (left, named)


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
        before=publish.written(publish.was, publish.dns.was, publish.left.was),
        after=publish.written(publish.now, publish.dns.now, publish.left.now),
        label=f"{publish.server.repository} · {publish.server.file}",
        declares=(publish.declares,),
        warnings=publish.warnings,
        flow=publish.flow,
    )


# What a press names of its command.
_ASKED: Final = frozenset(each.name for each in fields(PublishCommand))


@transaction.atomic
def publish_site(command: PublishCommand | RemoveSiteCommand, *, consented: Consented) -> OperationAsked:
    """Have the controller change the line and the server serve it."""

    publish = planned(command)
    if publish.back is not None:
        call_off(publish.back, consented)
    for work in waiting_on(publish.server) if publish.back is None else ():
        # The change asked now takes the place of one that waits for another.
        theirs = work.instance is not None and work.instance.key in (publish.name, publish.renames)
        if theirs and work.input["now"] != publish.now:
            go_on(work, {REFUSED: "Replaced by a newer change."})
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
        "domain": site["name"] if site else names["server" if loads(names) else "hostname"],
        "upstream": site["upstream"] if site else "",
    }


def _route(names: Mapping[str, str], acting: Principal, site: CaddySite | None = None) -> ManagedResource:
    """The record a publish acts on while it runs, which goes as it ends (``ProviderSpec.ends_with``)."""

    return declare_one(ROUTE_KIND, _spec(names, site), partial(save_carried, principal=acting))[0]


def _input(
    names: Mapping[str, str], *, approved: str = "", was: CaddySite | None = None, now: CaddySite | None = None
) -> PublishAsked:
    """What the controller is asked to change in git before the server is
    brought to it, whole, so nothing it writes is read from a record since."""

    return PublishAsked(repository=names["repository"], server=names["server"], was=was, now=now, approved=approved)


def landing(work: OperationRequest) -> Landing:
    """What a publish says in git: the site's line and the note above it, as the file holds them."""

    asked = cast(PublishAsked, work.input)
    was, now = asked["was"], asked["now"]
    said = (
        ("Site", line_of(was), line_of(now)),
        ("Note", was["note"] if was else "", now["note"] if now else ""),
    )
    return Landing(tuple(Move(what=what, before=old, after=new) for what, old, new in said if old != new))


def site_answers(operation: OperationRequest) -> dict[str, Any]:
    """Once a publish ended, read again what it changed. Once its server
    applied what git holds, have each name lead where it is served, and ask
    again for each change that waited on that. The name it was to settle is
    ``left`` where it was moved to since, and work that takes a change back
    settles none of that change's. One its server has yet to apply
    waits for that, however it ended, until git is read holding something else (``_settled``)."""

    if operation.completed_at is None:
        return {}
    names = named_by(operation)
    ask(reads=(ROUTE_KIND, SERVER_KIND))
    kept = git_host(names["repository"]).reading
    ask(reads=(kept,), subject=names["repository"] if kept in subject_clocks() else "")
    server, said, undoes = site_servers().get(names["server"]), status_of(operation), takes_back(operation)
    if not said.applied:
        if said.put_back or undoes or operation.state == OperationRequest.State.CANCELLED or rejected(operation):
            return {}
        return {WAITS: NEEDS_APPROVAL if said.waits_for else "Retrying"}
    if said.answered:
        answered = said.answered.model_dump(mode="json")
        readings.record(readings.SITES_ANSWERED + names["server"], answered, observed_at=operation.completed_at)
    if server is None:
        return {}
    if undoes:
        names = {**names, **dict.fromkeys(("renames", "answer", "name", "back"), "")}
    # A change asked before names could change says none.
    if renames := names.get("renames"):
        follow(renames, names["hostname"])
    if (row := operation.instance) is not None and not resolves(names["hostname"], server).unwritten:
        # What was a person's to point leads there now.
        held = carried(row)
        weighed = tuple(each for each in held.weighed if each.label != DNS_NAME or not each.because)
        row.carries = held.model_copy(update={"weighed": weighed}).stored
        row.save(update_fields=["carries"])
    moved = _moved_since(names, server)
    named = _named(operation, {**names, **dict.fromkeys(moved, "")}, server)
    _go_on(server, loaded=True)
    return {"names": [str(each.pk) for each in named], "left": get_text_list([*moved.values()], "and")}


def _moved_since(names: Mapping[str, str], server: SiteServer) -> dict[str, str]:
    """What a change was to settle that is not its to touch any more, each by
    where its name leads: one it takes away leads to another server, or one it
    writes is neither where the change saw it nor where it is to be."""

    renames, known = names.get("renames"), {}
    if renames or not names["name"]:
        found = resolves(names["hostname"], server)
        known["answer"] = found.was, (names["led"], names["answer"] or found.was)
    for leaves in ("name", "back"):
        if names.get(leaves):
            found = resolves(renames or names["hostname"], server)
            known[leaves] = found.was, (found.now, names[leaves])
    return {what: leads for what, (leads, its) in known.items() if leads not in ("", *its)}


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
    if back := names.get("back"):
        writes[names["renames"]] = back
    acting, flow = acting_for(operation), Flow(WORKFLOW, names["hostname"])
    with own_operation(operation, operation=PUBLISH, principal=acting):
        save = partial(save_carried, principal=acting)
        records = [
            (declare_one(NAME_KIND, {"domain": name, "answer": answer}, save)[0], OperationRequest.Action.RECONCILE)
            for name, answer in writes.items()
            if answer
        ]
    # A name's every record goes with it, the one of each family.
    record = ManagedResource.objects.filter(key=names["name"]).first() if names["name"] else None
    gone = ManagedResource.objects.filter(kind=NAME_KIND, spec__domain=record.spec["domain"]) if record else ()
    records += [(each, OperationRequest.Action.DELETE) for each in gone]
    return [
        queue_carried(record, action, asked=operation, once=f"name:{operation.pk}:{record.pk}", flow=flow)
        for record, action in records
    ]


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


def _whole(work: OperationRequest) -> tuple[Mapping[str, str], PublishAsked, Flow]:
    """What ``work`` was asked for, to be asked again: what its workflow names, its input and its workflow."""

    names, asked = named_by(work), cast(PublishAsked, work.input)
    given = _input(names, was=asked["was"], now=asked["now"], approved=asked["approved"])
    return names, given, Flow(WORKFLOW, names["hostname"], carried(work.instance) if work.instance else None)


def _go_on(server: SiteServer, *, loaded: bool = False) -> bool:
    """Ask again for each change of ``server`` that is unfinished, as who
    asked for it, and, once it ``loaded`` its folder, for each load someone
    asked that waits: whether there was any."""

    works = unfinished(server)
    if loaded:
        theirs = (each for each in waiting_on(server) if not is_hq(each.requested_actor, each.requested_interface))
        works += tuple(
            each for each in theirs if each.instance is not None and each.instance.key == folder_of(server.name)
        )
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
    time it was asked before. One due later has the server read again then."""

    if not {SERVER_KIND, *(host.reading for host in GIT_HOSTS)}.intersection(kinds):
        return
    for server in site_servers().values():
        _settled(server)
        behind = Behind.of(server)
        if behind.due and not _go_on(server):
            _bring(behind, principal)
        elif server.answers and server.caddy is not None and server.caddy.installed == server.files:
            _go_on(server, loaded=True)
        elif behind.again is not None and not behind.due:
            owe(own((SERVER_KIND,)), behind.again)


def _settled(server: SiteServer) -> None:
    """End the wait of each change git was read since holding something else for."""

    for work in waiting_on(server):
        key, now = work.instance.key if work.instance is not None else "", (work.input or {}).get("now")
        read = work.completed_at and server.files_at and server.files_at > work.completed_at
        if read and key != folder_of(server.name) and server.site(key) != now:
            go_on(work, {REFUSED: "It changed in git."})


def load_approved(
    server: SiteServer, caddyfile: str, *, asked: OperationRequest, within: str = "", let_at: str = ""
) -> OperationRequest:
    """Have ``server`` load its folder with the Caddy files approved in
    ``asked``, as who asked and approved that, once for it: a step of the instance ``within`` too, by name.
    ``let_at`` is when they were approved, where that was before ``asked``'s own work."""

    load, acting = loading(server), acting_for(asked)
    permit(command_spec(APPROVE), held_now(acting))
    with own_operation(asked, operation=LOAD, principal=acting):
        route = _route(load.names, acting)
    given, once = _input(load.names, approved=caddyfile), f"load:{asked.pk}:{server.name}"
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
    given = _input(load.names)
    # A commit goes as one: while its setup waits, the server says what it would load, which is approved with that.
    if setup_of(behind.server.repository) is not None:
        given["compares"] = True
    with hqs_own(LOAD):
        route = _route(load.names, principal)
        fields = asked_fields(principal, reason="", generation=route.generation, **given)
        once = f"load:{behind.last.pk if behind.last else behind.server.name}"
        enqueue(OperationRequest.Action.PUBLISH, lambda: (route, fields), once=once, flow=load.flow)
    ask()


def files_moved(work: OperationRequest, of: str = "") -> tuple[dict[str, str], dict[str, str]]:
    """Its server's two files as they stand and as loading what ``work`` waits for would
    leave them, each by its name after whose it is, ``of``."""

    changes = status_of(work).changes
    before: Mapping[str, Any] = (changes.was if changes else None) or {}
    after: Mapping[str, Any] = changes.now if changes else {}
    was, now = (
        {f"{of}Caddyfile": each.get("caddyfile", ""), f"{of}sites.caddy": each.get("sites", "")}
        for each in (before, after)
    )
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

    *others, last = [(_able(site_servers()[each.names["server"]]), each) for each in current]
    names, given, flow = _whole(last[1].work)
    asked = _asked(names, flow, consented=consented, approved=last[1].waits_for, was=given["was"], now=given["now"])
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

    load = loading(_able(current))
    return _asked(load.names, load.flow, consented=consented)


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            PUBLISH,
            "Publish a site on a server whose Caddy loads its sites from git.",
            Effect.INFRASTRUCTURE_CHANGE,
            Capability.MANAGE_INFRASTRUCTURE,
            PublishCommand,
            publish_site,
            needs=(SERVED,),
            change=partial(_change, partial(PublishCommand, upstream="")),
            waits=every_call,
            subject_resource="services",
            label="Publish a site",
            verb="Publish",
            variants=((CHANGE, EDIT), (UNDO, "Undo"), (AGAIN, "Publish again"), (RETRY, f"{EDIT} and try again")),
            wants="publish a site",
            execution_notes=(
                "Change the name's one line in the server's file, commit it, open a pull request and merge it at once.",
                "The server loads it and checks each site. If one stops answering, the change is reverted.",
                "Write its name in AdGuard Home once it answers, where HQ writes names in its domain.",
                "Take the name it gives up out of AdGuard Home, where HQ keeps it and it leads to that server.",
                "Wait for an operator to approve the server's Caddy files where more than this site changed or went.",
                "The change names the new and previous address.",
                "Undo sends the lines as they were.",
            ),
            tools=("github_app", "forgejo", "ssh", "adguard"),
            lands=True,
        ),
        CapabilitySpec(
            REMOVE,
            "Take a site offline.",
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
            tools=("github_app", "forgejo", "ssh", "adguard"),
            lands=True,
        ),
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
