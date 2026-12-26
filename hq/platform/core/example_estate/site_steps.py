"""What the machines whose Caddy takes its sites from git serve, and the uptime
page published at a second name of the edge machine by its one press, each step through the path a real one takes: the press, what the
controller says of it as it goes, and its report, which writes the name."""

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.application.derivation_testing import frozen

from . import automation, doors
from .names import ADGUARD, CADDY_FOLDERS, EDGE, EDGE_NAME, EDGE_PORT, LAN, ZONE, hexed
from .sweep import amend
from .update_steps import Passes
from .work import APPS

GOING, WAITS, PUT_BACK, DONE = "going", "waits", "put-back", "done"
# Served, but its name led elsewhere, is not HQ's to write, or shows a certificate its server does not trust.
MOVES, UNWRITTEN, UNTRUSTED = "moves", "unwritten", "untrusted"
# The edge machine's own folder: its load waits or is refused, it never loaded, or its file cannot be read.
LOAD_WAITS, LOAD_REFUSED, NEVER_LOADED, UNREADABLE = "load-waits", "load-refused", "never-loaded", "unreadable"
SITE, ELSEWHERE = f"monitor.{ZONE}", "monitor.example.org"
_NUMBER = 71
_SNIPPET, _NOTE = "signed_in", "The uptime page, once signed in"
_UPSTREAM = str(EDGE_PORT)
MERGED = hexed("site-merged", SITE, length=40)
# The Caddyfile that waits, by its git blob.
CADDYFILE = hexed("caddyfile", SITE, length=40)
_CLAIMS = ("caddy.route", "publish")
_TOLD = f"{EDGE}'s Caddyfile changed. It loads once it is approved in HQ."
_REASON = f"{SITE} answers 502."
_UNADAPTED = f"{EDGE}'s Caddy cannot load it: parsing caddyfile tokens for 'reverse_proxy': wrong argument count"
# Its server's folder with the site in it, and as it stood before.
FOLDER, STOOD = hexed("folder", SITE, length=40), hexed("folder", EDGE, length=40)
# What its server last served, and what waits: sign-in told who may enter.
_SERVES = """{
\temail ops@example.com
}

(app) {
\t{args[0]} {
\t\treverse_proxy {args[1]}
\t}
}

(signed_in) {
\t{args[0]} {
\t\tforward_auth auth:9091 {
\t\t\turi /api/authz/forward-auth
\t\t}
\t\treverse_proxy {args[1]}
\t}
}

import sites.caddy
"""
_CHANGED = _SERVES.replace("forward-auth\n", "forward-auth\n\t\t\tcopy_headers Remote-User Remote-Groups\n")


def loaded(owner=None) -> None:
    """Each server's folder loaded by the operator, days ago, and served since."""

    for folder in CADDY_FOLDERS:
        with frozen(timezone.now() - timedelta(days=6)) as clock:
            said: dict[str, Any] = {}
            _load(owner, folder["server"], said, works=partial(_loads, folder, said, clock.shift))


def _load(owner, server: str, said: dict[str, Any], *, key: str = "example-load", **ends: Any) -> None:
    from hq.platform.application.site_publish import LOAD

    person, _agent, _approver = automation.askers(owner)
    automation.pressed(LOAD, {"server": server}, person=person, key=f"{key}-{server}")
    doors.settled(_CLAIMS, said, **ends)


def _loads(folder: dict[str, Any], said: dict[str, Any], passes: Passes) -> None:
    passes(timedelta(seconds=6))
    names = [site["name"] for site in folder["sites"]]
    commit = hexed("site-loaded", EDGE, length=40)
    said.update(served={"at": _now(), "commit": commit, "tree": folder["tree"], "names": names}, folder=folder["tree"])
    passes(timedelta(seconds=1))
    said.update(answered={"at": _now(), "sites": [{"name": name, "answers": True} for name in names]})


def stands(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The edge machine left as ``at`` says, its folder in git moved on since it was served."""

    from hq.domains.control_plane.models import OperationRequest, WorkflowInstance

    problem = "sites.caddy, line 2, is no site: import app" if at == UNREADABLE else ""
    if at == NEVER_LOADED:
        WorkflowInstance.objects.filter(key=EDGE).delete()
        OperationRequest.objects.filter(input__server=EDGE).delete()
        return
    _edge(lambda folder: {**folder, "tree": FOLDER, "problem": problem})
    said: dict[str, Any] = {}
    if at == LOAD_WAITS:
        works = partial(_waits, said, passes)
        _load(owner, EDGE, said, key="example-load-again", works=works, told=_TOLD)
    elif at == LOAD_REFUSED:
        said.update(folder=FOLDER, refused=_UNADAPTED)
        works = partial(passes, timedelta(seconds=4))
        _load(owner, EDGE, said, key="example-load-again", works=works, refused=_UNADAPTED)


def publishing(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The site published by ``owner`` and left as ``at`` says, each step's
    length said to ``passes``, which a held clock moves on by."""

    from hq.platform.application.security import web_principal
    from hq.platform.application.site_publish import PUBLISH

    name = ELSEWHERE if at == UNWRITTEN else SITE
    if at == MOVES:
        _led_elsewhere()
    site = {"snippet": _SNIPPET, "upstream": _UPSTREAM, "note": _NOTE}
    automation.pressed(
        PUBLISH, {"hostname": name, "server": EDGE, **site}, person=web_principal(owner), key="example-site"
    )
    said: dict[str, Any] = {}
    if at == GOING:
        _under_way(said, passes)
    elif at == WAITS:
        _edge(lambda folder: _with(site | {"name": name}, folder))
        doors.settled(_CLAIMS, said, works=partial(_held_back, said, passes), told=_TOLD)
    elif at == PUT_BACK:
        doors.settled(_CLAIMS, said, works=partial(_undone, said, passes), refused=_REASON)
    else:
        doors.settled(_CLAIMS, said, works=partial(_served, said, passes, name, untrusted=at == UNTRUSTED))
        _edge(lambda folder: _with(site | {"name": name}, folder))
        doors.settled(("adguard.rewrite", "reconcile"), {}, works=partial(passes, timedelta(seconds=1)))


def _led_elsewhere() -> None:
    """The site's name led to the main machine, which HQ wrote and serves nothing at it."""

    from hq.domains.control_plane.models import ManagedResource

    rewrite = {"domain": SITE, "answer": LAN}
    ManagedResource.objects.create(key="monitor-dns", kind="adguard.rewrite", spec=rewrite)
    amend("adguard.rewrite", {"connection_ref": ADGUARD, **rewrite})


def _edge(change: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """The edge machine's folder in git, as ``change`` makes it."""

    def changed(record: dict[str, Any]) -> dict[str, Any]:
        held = record["caddy_folders"]
        return {**record, "caddy_folders": [change(each) if each["server"] == EDGE else each for each in held]}

    amend(REPOSITORY_KIND, change=changed, repository=f"example/{APPS}")


def _with(site: dict[str, str], folder: dict[str, Any]) -> dict[str, Any]:
    return {**folder, "tree": FOLDER, "sites": [*folder["sites"], site]}


def _now() -> str:
    return timezone.now().isoformat()


def _pull(number: int, commit: str) -> dict[str, Any]:
    url = f"https://github.com/example/{APPS}/pull/{number}"
    return {"at": _now(), "number": number, "url": url, "commit": commit}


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


def _served(said: dict[str, Any], passes: Passes, name: str, *, untrusted: bool) -> None:
    _in_git(said, passes)
    passes(timedelta(seconds=6))
    said.update(served={"at": _now(), "commit": MERGED, "tree": FOLDER, "names": [EDGE_NAME, name]}, folder=FOLDER)
    _answered(said, passes, name, answers=not untrusted, untrusted=untrusted)


def _answered(said: dict[str, Any], passes: Passes, name: str = SITE, **answer: bool) -> None:
    passes(timedelta(seconds=2))
    said.update(answered={"at": _now(), "sites": [{"name": EDGE_NAME, "answers": True}, {"name": name, **answer}]})


def _held_back(said: dict[str, Any], passes: Passes) -> None:
    _in_git(said, passes)
    _waits(said, passes)


def _waits(said: dict[str, Any], passes: Passes) -> None:
    passes(timedelta(seconds=2))
    said.update(waits_for=CADDYFILE, folder=FOLDER, caddyfile={"was": _SERVES, "now": _CHANGED})


def _undone(said: dict[str, Any], passes: Passes) -> None:
    _in_git(said, passes)
    _answered(said, passes, answers=False)
    passes(timedelta(seconds=5))
    undone = _pull(_NUMBER + 1, hexed("site-undone", SITE, length=40))
    said.update(refused=_REASON, put_back={**undone, "reason": _REASON}, folder=STOOD)
