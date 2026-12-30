"""What the machines whose Caddy takes its sites from git serve, and the uptime
page published at a second name of the edge machine by its one press, each step through the path a real one takes: the press, what the
controller says of it as it goes, and its report, which writes the name."""

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.github import INSTALLATION_KIND
from hq.platform.application.derivation_testing import frozen

from . import automation, doors
from .names import (
    ADGUARD,
    CADDY_FOLDERS,
    EDGE,
    EDGE_NAME,
    EDGE_PORT,
    HOME_NAME,
    HOME_PORT,
    LAN,
    SERVERS_URL,
    SSH,
    ZONE,
    hexed,
    tailnet_v4,
)
from .sweep import amend
from .update_steps import Passes
from .work import APPS

GOING, WAITS, TAKEN_BACK, PUT_BACK, DONE = "going", "waits", "taken-back", "put-back", "done"
# Served, but its name led elsewhere, was moved again since, is not HQ's to
# write, and by its own DNS leads there already, or shows a certificate its server does not trust.
MOVES, LEFT, UNWRITTEN, LED, UNTRUSTED = "moves", "left", "unwritten", "led", "untrusted"
# The edge machine's own folder: its load waits, a site let in without signing in or one gone, and HQ has it load
# again meanwhile, or is refused, or its file cannot be read, or its approved load failed, which HQ tried again.
LOAD_WAITS, LOAD_AGAIN, LOAD_REFUSED, UNREADABLE = "load-waits", "load-again", "load-refused", "unreadable"
LOAD_RETRIED = "load-retried"
# Both machines' folders, one's snippets moved to a shared file, by a commit that changes nothing else.
LOADS_WAIT = "loads-wait"
# One machine's Caddyfile and the other's sites, moved by a commit whose setup waits too, is being applied, or is done
# and its apps' release runs, or all of it is and one machine refused its files.
SETUPS = ("setup-lands", "setup-waits", "setup-releasing", "setup-refused")
SETUP_LANDS, SETUP_WAITS, SETUP_RELEASING, SETUP_REFUSED = SETUPS
STANDS = (LOAD_WAITS, LOAD_AGAIN, LOAD_REFUSED, LOAD_RETRIED, UNREADABLE, LOADS_WAIT)
SITE, ELSEWHERE = f"monitor.{ZONE}", "monitor.example.org"
# Where the site's name was moved to, an address of no machine of the estate's.
MOVED_TO = "198.51.100.77"
_NUMBER = 71
_SNIPPET, _NOTE = "sso", "The uptime page, once signed in"
_UPSTREAM = str(EDGE_PORT)
EDGE_NOTE = "Uptime of every site"
MERGED = hexed("site-merged", SITE, length=40)
# What waits, by the name an approval gives it.
CADDYFILE = hexed("caddyfile", SITE, length=40)
_CLAIMS = ("caddy.route", "publish")
_TOLD = f"{EDGE}'s Caddy files changed. They load once they are approved in HQ."
_REASON = f"{EDGE} refused {MERGED[:7]}: no answer through Caddy from {SITE}. It was put back in git as #{_NUMBER + 1}."
_UNADAPTED = {"file": "Caddyfile", "line": 12, "said": "caddy adapt failed at line 12 of Caddyfile"}
_UNREAD = {"file": "sites.caddy", "line": 2, "said": "line 2 of sites.caddy is not a site, a comment or empty"}
# Its server's files as they stood, by what git names each, and the sites with this one.
STOOD = next(folder["files"] for folder in CADDY_FOLDERS if folder["server"] == EDGE)
WITH_SITE = hexed("sites", SITE, length=40)
# What its server last served, and what waits: sign-in told who may enter.
_SERVES = """{
\temail ops@example.com
}

(app) {
\t{args[0]} {
\t\treverse_proxy 127.0.0.1:{args[1]}
\t}
}

(sso) {
\t{args[0]} {
\t\tforward_auth auth:9091 {
\t\t\turi /api/authz/forward-auth
\t\t}
\t\treverse_proxy 127.0.0.1:{args[1]}
\t}
}

import sites.caddy
"""
_LINE = f"import app {EDGE_NAME} {EDGE_PORT}\n"
_OPENED, _REMOVED = _LINE.replace("app", "sso"), f"import app old-{EDGE_NAME} {EDGE_PORT + 1}\n{_LINE}"
_CHANGED = _SERVES.replace("forward-auth\n", "forward-auth\n\t\t\tcopy_headers Remote-User Remote-Groups\n")
# The same, its snippets moved to the file each server's Caddyfile may import.
_SHARED = _CHANGED[_CHANGED.index("(app)") : _CHANGED.index("import sites.caddy")]
_SHARES = _CHANGED.replace(_SHARED, "import shared.caddy\n")


def loaded(owner=None) -> None:
    """Each server's folder loaded by the operator, days ago, and served since."""

    _home()
    for folder in CADDY_FOLDERS:
        holds(folder["server"], folder["files"])
        with frozen(timezone.now() - timedelta(days=6)) as clock:
            said: dict[str, Any] = {}
            _load(owner, folder["server"], said, works=partial(_loads, folder, said, clock.shift))
    with frozen(timezone.now() - timedelta(days=2)) as clock:
        _renoted(owner, clock.shift)


def _renoted(owner, passes: Passes) -> None:
    """The note of the edge machine's site changed by ``owner``, days ago."""

    from hq.platform.application.security import web_principal
    from hq.platform.application.site_publish import PUBLISH

    site = {"hostname": EDGE_NAME, "server": EDGE, "upstream": str(EDGE_PORT)}
    automation.pressed(PUBLISH, {**site, "note": EDGE_NOTE}, person=web_principal(owner), key="example-site-noted")
    said: dict[str, Any] = {}

    def works() -> None:
        passes(timedelta(seconds=7))
        said["merged"] = _pull(_NUMBER - 1, hexed("site-noted", EDGE_NAME, length=40))
        passes(timedelta(seconds=6))
        said.update(applied={"at": _now()}, judged=STOOD)
        passes(timedelta(seconds=2))
        said.update(answered={"at": _now(), "sites": [{"name": EDGE_NAME, "answers": True}]})

    doors.settled(_CLAIMS, said, works=works)
    _edge(lambda folder: {**folder, "sites": [{**each, "note": EDGE_NOTE} for each in folder["sites"]]})


def _home() -> None:
    """The name of the home's own as its machine serves it, with the
    certificate of its own authority."""

    expires = timezone.now() + timedelta(days=300)
    own = {"name": HOME_NAME, "provider": "Example Home CA", "domains": [HOME_NAME], "expires_on": expires.isoformat()}
    route = {"connection_ref": SSH, "domain": HOME_NAME, "upstream": f"{LAN}:{HOME_PORT}", "to_requested_host": False}
    amend("caddy.route", {**route, "admits": ["100.64.0.0/10", "127.0.0.0/8"], "certificate": own})


def holds(server: str, files: dict[str, str] | None, **said: Any) -> None:
    """What ``server``'s receiver last said: the ``files`` it holds, and what else is ``said``."""

    ref = EDGE if server == EDGE else SSH
    record = {"connection_ref": ref, "running": True, "installed": files, "outdated": "", **said}
    amend(SERVER_KIND, record, change=lambda _record: None, connection_ref=ref)


def _load(owner, server: str, said: dict[str, Any], *, key: str = "example-load", **ends: Any) -> None:
    from hq.platform.application.site_loads import LOAD

    person, _agent, _approver = automation.askers(owner)
    automation.pressed(LOAD, {"server": server}, person=person, key=f"{key}-{server}")
    doors.settled(_CLAIMS, said, **ends)


def _loads(folder: dict[str, Any], said: dict[str, Any], passes: Passes) -> None:
    passes(timedelta(seconds=6))
    said.update(applied={"at": _now()}, judged=folder["files"])
    passes(timedelta(seconds=1))
    said.update(answered={"at": _now(), "sites": [{"name": site["name"], "answers": True} for site in folder["sites"]]})


def stands(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The edge machine left as ``at`` says, its folder in git moved on since it was loaded, or both machines."""

    if at == LOADS_WAIT:
        _both_moved(f"example/{APPS}", passes)
        return
    if at == LOAD_RETRIED:
        passes(-timedelta(minutes=9))
    waits = at in (LOAD_WAITS, LOAD_AGAIN, LOAD_RETRIED)
    moved = {**STOOD, "sites" if waits else "caddyfile": CADDYFILE}
    _edge(lambda folder: {**folder, "files": moved, "fault": _UNREAD if at == UNREADABLE else None})
    said: dict[str, Any] = {}
    if waits:
        works = partial(_waits, said, passes, moved, _REMOVED if at == LOAD_AGAIN else _OPENED)
        _load(owner, EDGE, said, key="example-load-again", works=works, told=_TOLD)
        if at == LOAD_AGAIN:
            passes(timedelta(seconds=9))
            _loads_again({**moved, "sites": WITH_SITE})
        elif at == LOAD_RETRIED:
            _retried(owner, moved, passes)
    elif at == LOAD_REFUSED:
        said.update(judged=moved, refused=_UNADAPTED)
        works = partial(passes, timedelta(seconds=4))
        _load(
            owner,
            EDGE,
            said,
            key="example-load-again",
            works=works,
            refused=f"{EDGE} refused {MERGED[:7]}: {_UNADAPTED['said']}.",
        )


def _retried(owner, moved: dict[str, str], passes: Passes) -> None:
    """What waits approved by ``owner``, its machine out of reach then and as HQ asked again."""

    from hq.platform.application.caddy_files import contents
    from hq.platform.application.security import internal_principal
    from hq.platform.application.site_loads import APPROVE, folders_moved, waiting, waits_of
    from hq.platform.application.site_servers import site_servers

    repository = site_servers()[EDGE].repository
    read = {"repository": repository, "caddyfiles": contents(waits_of(waiting(repository)))}
    person, _agent, _approver = automation.askers(owner)
    automation.pressed(APPROVE, read, person=person, key="example-load-approved")
    works = partial(passes, timedelta(seconds=3))
    out_of_reach = partial(doors.settled, _CLAIMS, {"judged": moved}, works=works, refused=f"{EDGE} did not answer.")
    out_of_reach()
    passes(timedelta(minutes=6))
    folders_moved((SERVER_KIND,), principal=internal_principal("controller"))
    out_of_reach()


def covers_playbooks() -> None:
    """The playbooks' repository is one HQ may change."""

    from hq.domains.projects.models import Project

    url = f"https://github.com/{automation.SOURCE_REPOSITORY}"
    amend(
        INSTALLATION_KIND,
        change=lambda each: {**each, "repositories": [*each["repositories"], automation.SOURCE_REPOSITORY]},
    )
    Project.objects.create(name="Playbooks", slug="playbooks", repository_url=url, dependency_updates=True)


def with_setup(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """A commit that changes one machine's Caddyfile, takes a site off the other,
    and changes the setup they stand on and their apps: HQ is yet to preview its newest, or did, each machine
    said what its Caddy files change, and ``owner`` pressed the one Apply where ``at`` goes on."""

    from hq.platform.application.security import web_principal

    if at == SETUP_LANDS:
        automation.head_lands_unread()
    covers_playbooks()
    _both_moved(automation.SOURCE_REPOSITORY, passes)
    if at in (SETUP_RELEASING, SETUP_REFUSED):
        automation.head_releases(web_principal(owner))
    if at == SETUP_REFUSED:
        _one_refused(passes)


def _one_refused(passes: Passes) -> None:
    """The release under way done, and the loads after it: the edge machine's site stopped, and the other's loaded."""

    from hq.domains.control_plane.models import OperationRequest

    automation.finished(OperationRequest.objects.get(state=OperationRequest.State.CLAIMED))
    silent = {"file": "", "line": 0, "said": f"no answer through Caddy from {EDGE_NAME}"}
    loaded, refused = CADDY_FOLDERS
    answered = {
        "at": _now(),
        "sites": [{"name": site["name"], "answers": site["name"] != EDGE_NAME} for site in refused["sites"]],
    }
    doors.settled(
        _CLAIMS,
        {"judged": _moved(refused), "refused": silent, "answered": answered},
        refused=f"{refused['server']} rejected {MERGED[:7]}: {silent['said']}.",
    )
    said: dict[str, Any] = {}
    doors.settled(_CLAIMS, said, works=partial(_loads, {**loaded, "files": _moved(loaded)}, said, passes))


def _both_moved(repository: str, passes: Passes) -> None:
    """``repository`` holds both machines' folders, and a commit moved the files of
    each, which each machine said it waits to load."""

    from hq.platform.application.security import internal_principal
    from hq.platform.application.site_loads import folders_moved
    from hq.platform.application.site_servers import FORGEJO, GITHUB

    for host in (GITHUB, FORGEJO):
        amend(host.reading, change={"caddy_folders": []})
    moved = [{**each, "files": _moved(each)} for each in CADDY_FOLDERS]
    amend(GITHUB.reading, change={"caddy_folders": moved, "read_at": _now()}, repository=repository)
    folders_moved((GITHUB.reading,), principal=internal_principal("controller"))
    for _ in moved:
        said: dict[str, Any] = {}
        doors.settled(
            _CLAIMS, said, works=partial(_judged, said, passes), told="They load once they are approved in HQ."
        )


def _changed_on(server: str) -> str:
    return CADDYFILE if server == EDGE else hexed("caddyfile", server, "changed", length=40)


def _moved(folder: dict[str, Any]) -> dict[str, str]:
    server = folder["server"]
    if server == EDGE:
        return {**folder["files"], "sites": _changed_on(server)}
    return {**folder["files"], "caddyfile": _changed_on(server), "shared": hexed("shared", length=40)}


def _judged(said: dict[str, Any], passes: Passes) -> None:
    """What the load under way says of its server's Caddy files."""

    from hq.domains.control_plane.models import OperationRequest

    under_way = OperationRequest.objects.get(
        action=OperationRequest.Action.PUBLISH, state=OperationRequest.State.CLAIMED
    )
    server = under_way.input["server"]
    folder = next(each for each in CADDY_FOLDERS if each["server"] == server)
    _waits(said, passes, _moved(folder), _REMOVED if server == EDGE else _LINE)
    said.update(waits_for=_changed_on(server))


def _loads_again(files: dict[str, str]) -> None:
    """The list of sites changed in git too, so HQ has the machine load its folder by itself, and that runs."""

    from hq.platform.application.controller import claim_next_operation
    from hq.platform.application.security import internal_principal
    from hq.platform.application.site_loads import folders_moved
    from hq.platform.application.site_servers import git_host, site_servers

    _edge(lambda folder: {**folder, "files": files}, read_at=_now())
    reading = git_host(site_servers()[EDGE].repository).reading
    folders_moved((reading,), principal=internal_principal("controller"))
    with doors.controller("claim"):
        claim_next_operation(CONTROLLER, capabilities=(_CLAIMS,))


def publishing(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The site published by ``owner`` and left as ``at`` says, each step's
    length said to ``passes``, which a held clock moves on by."""

    from hq.platform.application.security import web_principal
    from hq.platform.application.site_publish import PUBLISH

    name = ELSEWHERE if at in (UNWRITTEN, LED) else SITE
    if at in (MOVES, LEFT):
        _leads(LAN)
    site = {"snippet": _SNIPPET, "upstream": _UPSTREAM, "note": _NOTE}
    automation.pressed(
        PUBLISH, {"hostname": name, "server": EDGE, **site}, person=web_principal(owner), key="example-site"
    )
    if at == LEFT:
        _leads(MOVED_TO)
    said: dict[str, Any] = {}
    if at == GOING:
        _under_way(said, passes)
    elif at in (WAITS, TAKEN_BACK):
        _edge(lambda folder: _with(site | {"name": name}, folder, caddyfile=CADDYFILE))
        doors.settled(_CLAIMS, said, works=partial(_held_back, said, passes), told=_TOLD)
        if at == TAKEN_BACK:
            _taken_back(web_principal(owner), passes)
    elif at == PUT_BACK:
        doors.settled(_CLAIMS, said, works=partial(_undone, said, passes), refused=_REASON)
    else:
        doors.settled(_CLAIMS, said, works=partial(_served, said, passes, name, at))
        _edge(lambda folder: _with(site | {"name": name}, folder))
        holds(EDGE, {**STOOD, "sites": WITH_SITE})
        if name == ELSEWHERE:
            _own_authority(name)
        doors.settled(("adguard.rewrite", "reconcile"), {}, works=partial(passes, timedelta(seconds=1)))


def _own_authority(name: str) -> None:
    """The site as the edge machine's next read has it, with the certificate its Caddy signs itself."""

    expires = _now(timedelta(hours=11))
    own = {
        "name": name,
        "provider": "Caddy Local Authority",
        "domains": [name],
        "not_before": _now(),
        "expires_on": expires,
    }
    route = {"connection_ref": EDGE, "domain": name, "upstream": f"127.0.0.1:{_UPSTREAM}", "to_requested_host": False}
    amend("caddy.route", {**route, "admits": ["0.0.0.0/0", "::/0"], "certificate": own})


def _taken_back(person: Any, passes: Passes) -> None:
    """The site undone while its server's Caddyfile waits, which waits on."""

    from hq.platform.application.site_publish import REMOVE

    passes(timedelta(seconds=9))
    automation.pressed(REMOVE, {"hostname": SITE, "server": EDGE}, person=person, key="example-site-undone")
    held = {**STOOD, "caddyfile": CADDYFILE}
    said: dict[str, Any] = {"merged": _pull(_NUMBER + 1, hexed("site-undone", SITE, length=40))}
    doors.settled(_CLAIMS, said, works=partial(_waits, said, passes, held), told=_TOLD)
    _edge(lambda folder: {**folder, "files": held, "sites": folder["sites"][:-1]})


def _leads(answer: str) -> None:
    """The site's name leads to ``answer``, which HQ wrote and serves nothing at it."""

    from hq.domains.control_plane.models import ManagedResource

    rewrite = {"domain": SITE, "answer": answer}
    ManagedResource.objects.update_or_create(key="monitor-dns", defaults={"kind": "adguard.rewrite", "spec": rewrite})
    amend("adguard.rewrite", {"connection_ref": ADGUARD, **rewrite}, change=lambda _record: None, domain=SITE)


def _edge(change: Callable[[dict[str, Any]], dict[str, Any]], **read: str) -> None:
    """The edge machine's folder in git, as ``change`` makes it, and what else is ``read`` of its repository."""

    from hq.platform.application.site_servers import git_host, site_servers

    def changed(record: dict[str, Any]) -> dict[str, Any]:
        held = record["caddy_folders"]
        return {**record, **read, "caddy_folders": [change(each) if each["server"] == EDGE else each for each in held]}

    repository = site_servers()[EDGE].repository
    amend(git_host(repository).reading, change=changed, repository=repository)


def _with(site: dict[str, str], folder: dict[str, Any], **files: str) -> dict[str, Any]:
    return {**folder, "files": {**STOOD, "sites": WITH_SITE, **files}, "sites": [*folder["sites"], site]}


def _now(later: timedelta = timedelta()) -> str:
    return (timezone.now() + later).isoformat()


def _pull(number: int, commit: str) -> dict[str, Any]:
    return {"at": _now(), "number": number, "url": f"{SERVERS_URL}/pulls/{number}", "commit": commit}


def _in_git(said: dict[str, Any], passes: Passes) -> None:
    passes(timedelta(seconds=7))
    said["merged"] = _pull(_NUMBER, MERGED)


def _under_way(said: dict[str, Any], passes: Passes) -> None:
    from hq.platform.application.controller import claim_next_operation, renew_operation

    with doors.controller("claim"):
        claimed = claim_next_operation(CONTROLLER, capabilities=(_CLAIMS,))["operation"]
    _in_git(said, passes)
    with doors.controller("renew"):
        renew_operation(claimed["id"], controller_id=CONTROLLER, status=said)


def _served(said: dict[str, Any], passes: Passes, name: str, at: str) -> None:
    _in_git(said, passes)
    passes(timedelta(seconds=6))
    said.update(applied={"at": _now()}, judged={**STOOD, "sites": WITH_SITE})
    untrusted, led = at == UNTRUSTED, tailnet_v4(EDGE) if at == LED else ""
    _answered(said, passes, name, answers=not untrusted, untrusted=untrusted, address=led)


def _answered(said: dict[str, Any], passes: Passes, name: str = SITE, **answer: Any) -> None:
    passes(timedelta(seconds=2))
    said.update(answered={"at": _now(), "sites": [{"name": EDGE_NAME, "answers": True}, {"name": name, **answer}]})


def _held_back(said: dict[str, Any], passes: Passes) -> None:
    _in_git(said, passes)
    _waits(said, passes, {**STOOD, "caddyfile": CADDYFILE, "sites": WITH_SITE})


def _waits(said: dict[str, Any], passes: Passes, files: dict[str, str], was: str = _LINE) -> None:
    """Git holds ``files``, and the server's sites ``was``."""

    passes(timedelta(seconds=2))
    caddyfile = _SERVES if files["caddyfile"] == STOOD["caddyfile"] else _CHANGED
    sites = f"{_LINE}# {_NOTE}\nimport {_SNIPPET} {SITE} {_UPSTREAM}\n" if files["sites"] == WITH_SITE else _LINE
    now = {"caddyfile": _SHARES, "shared": _SHARED} if "shared" in files else {"caddyfile": caddyfile}
    changes = {"was": {"caddyfile": _SERVES, "sites": was}, "now": {**now, "sites": sites}}
    said.update(waits_for=CADDYFILE, judged=files, changes=changes)


def _undone(said: dict[str, Any], passes: Passes) -> None:
    _in_git(said, passes)
    _answered(said, passes, answers=False)
    passes(timedelta(seconds=5))
    refused = {"file": "", "line": 0, "said": f"no answer through Caddy from {SITE}"}
    undone = _pull(_NUMBER + 1, hexed("site-undone", SITE, length=40))
    said.update(refused=refused, put_back=undone, judged={**STOOD, "sites": WITH_SITE})
