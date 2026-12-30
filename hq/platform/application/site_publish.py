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
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, fields, replace
from functools import partial
from typing import Annotated, Any, Final, cast

from django.db import transaction
from django.utils.text import get_text_list
from pydantic import Field, StringConstraints

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.names import HOSTNAME_LENGTH, SITE_NAME_PATTERN, normalized_hostname
from hq.domains.control_plane.observations.caddy import SERVER_KIND, CaddySite
from hq.domains.control_plane.provider_adapters.caddy import NOTE, SITE_UPSTREAM, SNIPPET, PublishAsked
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.platform.core.attribution import own_operation

from . import readings
from .approval_subjects import Change, Declaration, every_call
from .change_flow import UNDO, call_off, hands, takes_back
from .command_fields import Checked, Describe
from .effects import Effect
from .integration_specs import CapabilitySpec
from .reasons import Reason
from .record_errors import PolicyError, RecordNotFound
from .records.commands import EDIT
from .references import Kind
from .resource_operations import (
    ACTION_CAPABILITY,
    OperationAsked,
    acting_for,
    carry_on,
    declare_one,
    queue_carried,
    request_step,
)
from .security import Capability, Principal
from .sequences import HeldBack, one_at_a_time
from .site_servers import (
    LETS_IN,
    NAME_KIND,
    NEEDS_APPROVAL,
    NOWHERE,
    PLAIN,
    PRIVATE_CA,
    ROUTE_KIND,
    SERVED,
    SIGNED_IN,
    SSO,
    Resolves,
    SiteServer,
    certified,
    folder_of,
    git_host,
    leads_to,
    leaving,
    led,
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
lazy from .cadence import ask
lazy from .capabilities import Consented, consent
lazy from .containers.standard import hands_out_docker
lazy from .doors import is_hq
lazy from .entity_links import entity_link
lazy from .hq_self import hq_hostnames, sign_in_hostname
lazy from .infrastructure import save_carried
lazy from .instance_rows import REFUSED, WAITS, Carried, Move, Place, Weighed, carried, go_on, named_by
lazy from .landings import Landing
lazy from .pins import follow
lazy from .sequence_steps import Flow
lazy from .sweep_verdict import subject_clocks
lazy from .whereabouts import holder

# The workflow each is a step of (``site_flow``), by its name.
WORKFLOW: Final = "site"
# What a change calls each name it moves, with where that leads.
DNS_NAME = "DNS name"
PUBLISH: Final[str] = ACTION_CAPABILITY[OperationRequest.Action.PUBLISH]
# Its presses beside the form's own, by the words each says.
CHANGE, AGAIN, RETRY, REVIEW = "change", "again", "retry", "review"
# The capability that takes a site away.
REMOVE: Final = "service.remove"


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
        api="The publish to undo, by its `operation.id`. The name then points where it did before that publish. Empty for none.",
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
        ways = (self.name, self.dns, leads), (self.renames, self.left, left)
        at = [led(name, address) for name, way, address in ways if address and not way.unwritten]
        named = {DNS_NAME: get_text_list(at, "and")} if at else {}
        return {self.server.file: f"{text_of(site)}\n" if site else "", **lets_in, **named}

    @property
    def _behind(self) -> str:
        return machine_behind(self.server, self.renames or self.name)

    def _hands_out_docker(self, port: str) -> bool:
        return hands_out_docker(self._behind, holder(self._behind, port))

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
        ways = (self.name, self.dns), *([(self.renames, self.left)] if self.left.was != self.left.now else [])
        weighed = tuple(
            Weighed(label=DNS_NAME, said=said, because=way.unwritten) for name, way in ways if (said := way.moves(name))
        )
        return Flow(WORKFLOW, self.name, Carried(names=self.names, moves=(move,), on=on, weighed=weighed))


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


def able(server: SiteServer) -> SiteServer:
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
    server = able(_server(command, stands))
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
    """The snippet that serves ``name``: the one its line had ``before`` what
    is undone, or its site's own; else, of those any site may use, one that lets
    in who is ``asked`` and has a certificate for it (``LETS_IN``)."""

    its = [site["snippet"] for site in (was, before) if site]
    asked = asked or next(iter(its), "")
    back = before is not None and asked == before["snippet"]
    if asked in its and asked in server.snippets and (back or asked not in LETS_IN):
        return asked
    lets_in = [each for each in server.offered if not asked or LETS_IN[each] == LETS_IN.get(asked)]
    if not lets_in:
        raise RecordNotFound(
            "That server has no single sign-on. Clear Require SSO, or choose an app on a server that has it."
            if asked == SSO
            else "That server's Caddyfile has no such snippet. Choose a listed snippet.",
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
    return ask_publish(publish.names, publish.flow, consented=consented, was=publish.was, now=publish.now)


def ask_publish(
    names: Mapping[str, str], flow: Flow, *, consented: Consented, approved: str = "", **sites: CaddySite | None
) -> OperationAsked:
    return request_step(
        route_of(names, consent(consented).principal, sites.get("now")),
        OperationRequest.Action.PUBLISH,
        consented=consented,
        flow=flow,
        carries={**publish_input(names, approved=approved, **sites)},
    )


def _spec(names: Mapping[str, str], site: CaddySite | None) -> dict[str, Any]:
    return {
        "connection_ref": names["connection_ref"],
        "domain": site["name"] if site else names["server" if loads(names) else "hostname"],
        "upstream": site["upstream"] if site else "",
    }


def route_of(names: Mapping[str, str], acting: Principal, site: CaddySite | None = None) -> ManagedResource:
    """The record a publish acts on while it runs, which goes as it ends (``ProviderSpec.ends_with``)."""

    return declare_one(ROUTE_KIND, _spec(names, site), partial(save_carried, principal=acting))[0]


def publish_input(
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
    applied what git holds, have each name lead where it is served, that of each
    change that waited on it too (``settled_by``). The name it was to settle is
    ``left`` where it was moved to since, and work that takes a change back
    settles none of that change's. A name it serves no more goes, whichever
    commit took its line. One its server has yet to apply
    waits for that, however it ended, until git is read holding something else (``end_settled``)."""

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
    left: set[str] = set()
    if said.answered:
        key, answered = readings.SITES_ANSWERED + names["server"], said.answered.model_dump(mode="json")
        if (before := readings.stored(key)) is not None:
            left = {each["name"] for each in before.value["sites"]} - {each["name"] for each in answered["sites"]}
        readings.record(key, answered, observed_at=operation.completed_at)
    if server is None:
        return {}
    # Each name is filed with the change that put it there or took it away, so
    # those go before what else the server answered for.
    for work in (operation, *waiting_on(server)):
        left -= {named_by(work).get(each, "") for each in ("hostname", "renames")}
    carry_on_waiting(server, loaded=True)
    return _names_settled(operation, server, left)


def _names_back(operation: OperationRequest, names: Mapping[str, str], server: SiteServer) -> dict[str, str]:
    """What work that takes back the change of ``names`` settles: nothing of one its server never
    loaded, else that its name leads where it did before, or goes with its site."""

    back = OperationRequest.objects.get(pk=takes_back(operation))
    served, led = settled_by(back, operation) != back, names["led"] if names["answer"] else ""
    gone = served and not led and not (operation.input or {}).get("now")
    settles = {"answer": led if served else "", "name": leaving(names["hostname"], server)[1] if gone else ""}
    return {**names, "led": names["answer"], "renames": "", "back": "", **settles}


def _names_settled(operation: OperationRequest, server: SiteServer, left: Set[str] = frozenset()) -> dict[str, Any]:
    """Have the name a change is of lead where ``server``, which loaded that,
    serves it, and take away each it ``left`` out, as a removal of its site would."""

    names = named_by(operation)
    if takes_back(operation):
        names = _names_back(operation, names, server)
    # A change asked before names could change says none.
    if renames := names.get("renames"):
        follow(renames, names["hostname"])
    if (row := operation.instance) is not None and not resolves(names["hostname"], server).unwritten:
        # What was a person's to point leads there now.
        held = carried(row)
        its = f"{names['hostname']} "
        weighed = tuple(each for each in held.weighed if not (each.because and each.said.startswith(its)))
        row.carries = held.model_copy(update={"weighed": weighed}).stored
        row.save(update_fields=["carries"])
    moved = _moved_since(names, server)
    gone = {name for name in left if not stays(name) and not _kept(name, server) and leaving(name, server)[1]}
    named = _named(operation, {**names, **dict.fromkeys(moved, "")}, server, gone)
    return {"names": [str(each.pk) for each in named], "left": get_text_list([*moved.values()], "and")}


def _kept(name: str, server: SiteServer) -> bool:
    """Whether a line in git still has ``name``, or another server serves it.
    ``server``'s own routes may be as they were read before it loaded."""

    taken = served_by(name, but=server)
    return server_of(name) is not None or (taken is not None and taken[0] != server.name)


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


def _named(
    operation: OperationRequest, names: Mapping[str, str], server: SiteServer, gone: Set[str]
) -> list[OperationRequest]:
    """The work that writes the name of each site of ``server`` that answered
    and has none, where HQ writes names in its domain, and of the one
    ``operation`` put there, or that takes away the name of the one it took out and each ``gone``."""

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
    goes = gone | ({record.spec["domain"]} if record else set())
    leaves = ManagedResource.objects.filter(kind=NAME_KIND, spec__domain__in=goes)
    records += [(each, OperationRequest.Action.DELETE) for each in leaves]
    return [
        queue_carried(record, action, asked=operation, once=f"name:{operation.pk}:{record.pk}", flow=flow)
        for record, action in records
    ]


def settled_by(work: OperationRequest, until: OperationRequest | None = None) -> OperationRequest:
    """The publish whose server's word ``work`` is judged by: where that saved its change and left its
    server waiting, the first since that had it load its folder, whoever asked, before ``until`` ended; else itself."""

    if work.completed_at is None or not status_of(work).waits_for:
        return work
    since = OperationRequest.objects.filter(
        action=OperationRequest.Action.PUBLISH,
        input__server=(work.input or {}).get("server"),
        completed_at__gt=work.completed_at,
        result__status__has_key="applied",
    )
    if until is not None and until.completed_at is not None:
        since = since.filter(completed_at__lt=until.completed_at)
    return since.order_by("completed_at").first() or work


def asked_whole(work: OperationRequest) -> tuple[Mapping[str, str], PublishAsked, Flow]:
    """What ``work`` was asked for, to be asked again: what its workflow names, its input and its workflow."""

    names, asked = named_by(work), cast(PublishAsked, work.input)
    given = publish_input(names, was=asked["was"], now=asked["now"], approved=asked["approved"])
    return names, given, Flow(WORKFLOW, names["hostname"], carried(work.instance) if work.instance else None)


def carry_on_waiting(server: SiteServer, *, loaded: bool = False) -> bool:
    """Settle each change of ``server`` that its load since took up
    (``settled_by``), and ask again for each other that is unfinished, as who
    asked for it, and, once it ``loaded`` its folder, for each load someone
    asked that waits: whether any was asked again."""

    works = unfinished(server)
    if loaded:
        theirs = (each for each in waiting_on(server) if not is_hq(each.requested_actor, each.requested_interface))
        works += tuple(
            each for each in theirs if each.instance is not None and each.instance.key == folder_of(server.name)
        )
    left = [work for work in works if settled_by(work) == work]
    for work in works:
        carry_on(work, _again if work in left else partial(_names_settled, server=server))
    return bool(left)


def _again(work: OperationRequest) -> dict[str, str]:
    names, given, flow = asked_whole(work)
    acting, once = acting_for(work), f"again:{work.pk}"
    with own_operation(work, operation=PUBLISH, principal=acting):
        route = route_of(names, acting, given["now"])
    again = queue_carried(route, OperationRequest.Action.PUBLISH, asked=work, once=once, carries={**given}, flow=flow)
    return {"again": str(again.pk)}


def end_settled(server: SiteServer) -> None:
    """End the wait of each change git was read since holding something else for."""

    for work in waiting_on(server):
        key, now = work.instance.key if work.instance is not None else "", (work.input or {}).get("now")
        read = work.completed_at and server.files_at and server.files_at > work.completed_at
        if read and key != folder_of(server.name) and server.site(key) != now:
            go_on(work, {REFUSED: "It changed in git."})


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
    )
