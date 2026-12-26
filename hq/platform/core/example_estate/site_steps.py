"""The uptime page published at a second name of the edge machine by its one
press, each step through the path a real one takes: the press, what the
controller says of it as it goes, and its report, which writes the name."""

from datetime import timedelta
from functools import partial
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.control_plane.observations.github import REPOSITORY_KIND

from . import automation, doors
from .names import EDGE, EDGE_CONTAINER, EDGE_NAME, EDGE_PORT, ZONE, hexed
from .sweep import amend
from .update_steps import Passes
from .work import APPS

GOING, WAITS, PUT_BACK, DONE = "going", "waits", "put-back", "done"
SITE = f"monitor.{ZONE}"
_NUMBER = 71
_SNIPPET, _NOTE = "signed_in", "The uptime page, once signed in"
_UPSTREAM = f"{EDGE_CONTAINER}:{EDGE_PORT}"
_COMMITTED, MERGED = hexed("site", SITE, length=40), hexed("site-merged", SITE, length=40)
_CLAIMS = ("caddy.route", "publish")
_REASON = f"{SITE} answers 502."
FOLDER = hexed("folder", SITE, length=40)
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
_WAITS = _SERVES.replace("forward-auth\n", "forward-auth\n\t\t\tcopy_headers Remote-User Remote-Groups\n")


def publishing(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The site published by ``owner`` and left as ``at`` says, each step's
    length said to ``passes``, which a held clock moves on by."""

    from hq.platform.application.security import web_principal
    from hq.platform.application.site_publish import PUBLISH

    asked = {"hostname": SITE, "server": EDGE, "upstream": _UPSTREAM, "snippet": _SNIPPET, "note": _NOTE}
    automation.pressed(PUBLISH, asked, person=web_principal(owner), key="example-site")
    said: dict[str, Any] = {}
    if at == GOING:
        _under_way(said, passes)
        return
    if at == DONE:
        doors.settled(_CLAIMS, said, works=partial(_served, said, passes))
        site = {"name": SITE, "snippet": _SNIPPET, "upstream": _UPSTREAM, "note": _NOTE}
        amend(REPOSITORY_KIND, change=partial(_with, site), repository=f"example/{APPS}")
        doors.settled(("adguard.rewrite", "reconcile"), {}, works=partial(passes, timedelta(seconds=1)))
        return
    stops = _held_back if at == WAITS else _undone
    doors.settled(_CLAIMS, said, works=partial(stops, said, passes), refused=_REASON if at == PUT_BACK else _WAITING)


_WAITING = f"{EDGE} at {MERGED[:7]}: its Caddyfile changed."


def _with(site: dict[str, str], record: dict[str, Any]) -> dict[str, Any]:
    return {
        **record,
        "front_doors": [{**door, "tree": FOLDER, "sites": [*door["sites"], site]} for door in record["front_doors"]],
    }


def _now() -> str:
    return timezone.now().isoformat()


def _pull(number: int, commit: str) -> dict[str, Any]:
    url = f"https://github.com/example/{APPS}/pull/{number}"
    return {"at": _now(), "number": number, "url": url, "commit": commit}


def _in_git(said: dict[str, Any], passes: Passes) -> None:
    passes(timedelta(seconds=3))
    said["written"] = {"at": _now(), "commit": _COMMITTED}
    passes(timedelta(seconds=4))
    said["merged"] = _pull(_NUMBER, MERGED)


def _under_way(said: dict[str, Any], passes: Passes) -> None:
    from hq.platform.application.controller import claim_next_operation, renew_operation

    with doors.controller("claim"):
        claimed = claim_next_operation(CONTROLLER, capabilities=(_CLAIMS,))["operation"]
    _in_git(said, passes)
    with doors.controller("renew"):
        renew_operation(claimed["id"], controller_id=CONTROLLER, status=said)


def _served(said: dict[str, Any], passes: Passes, *, answers: bool = True) -> None:
    _in_git(said, passes)
    passes(timedelta(seconds=6))
    sites = [{"name": EDGE_NAME, "answers": True}, {"name": SITE, "answers": answers}]
    said.update(served={"at": _now(), "commit": MERGED}, folder=FOLDER)
    passes(timedelta(seconds=2))
    said.update(answered={"at": _now(), "sites": sites})


def _held_back(said: dict[str, Any], passes: Passes) -> None:
    _in_git(said, passes)
    said.update(refused="waits_for_approval", waits_for=MERGED, folder=FOLDER)
    said.update(caddyfile={"was": _SERVES, "now": _WAITS})


def _undone(said: dict[str, Any], passes: Passes) -> None:
    _served(said, passes, answers=False)
    passes(timedelta(seconds=5))
    undone = _pull(_NUMBER + 1, hexed("site-undone", SITE, length=40))
    said.update(refused="server", put_back={**undone, "reason": _REASON})
