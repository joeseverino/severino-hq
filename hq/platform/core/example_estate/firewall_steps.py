"""One path of the machine's firewall added, changed or removed from its page,
each step through the path a real one takes: the press, the controller's report
of the merge, HQ's own preview at that commit, and the apply HQ asks for where
the preview says that change and no other."""

from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.platform.application.approvals import APPROVE
from hq.platform.application.capabilities import run_capability
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.firewall_change import REMOVE, SET
from hq.platform.application.security import cli_principal

from . import automation, doors
from .names import EDGE, FIREWALL, MACHINE, hexed
from .sweep import amend

PATH = "photos-answer"
_ADDED = "nas-immich"
_LIST = f"firewall/{MACHINE}/paths.yml"
_HEAD, _BY_HAND = (hexed("playbooks", f"firewall {which}", length=40) for which in ("head", "by hand"))
_NUMBER = 74
# What the preview writes of a machine that is to load other rules.
_RULES = f"""PLAY [Each server's firewall] ***

TASK [host_firewall : Check the rules load over the live ones] ***
changed: [{MACHINE}]

TASK [host_firewall : Write the rules a boot loads] ***
--- before: /etc/nftables.conf
+++ after: /srv/example/ansible.d/source
@@ -40,3 +40,3 @@
-\t\t\t"tailscale0" . 192.0.2.20 . tcp . 2283 comment "{PATH}",
+\t\t\t"tailscale0" . 192.0.2.20 . tcp . 2284 comment "{PATH}",

changed: [{MACHINE}]

"""


def _said(at: str) -> tuple[str, str, str]:
    """What the preview says becomes of the path that ``at`` changes: its name, that, and in the playbook's words."""

    match at:
        case "added":
            return _ADDED, "added", "The storage box backs up the photos. The storage box to Immich, TCP 2283."
        case "removed":
            return PATH, "removed", "The edge machine to Immich, TCP 2283."
        case _:
            now = "Now: the edge machine to Immich, TCP 2284. Before: 2283."
            return PATH, "changed", f"The edge machine asks whether the photos answer. {now}"


def _asks(at: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """The command that ``at`` presses, what it sends, and every path once git holds it."""

    paths = FIREWALL["paths"]
    was = next(each for each in paths if each["name"] == PATH)
    named = {"server": MACHINE, "name": PATH}
    if at == "removed":
        return REMOVE, named, [each for each in paths if each is not was]
    if at in ("added", "agent-asked"):
        ends = {each["name"]: {name: each[name] for name in ("name", "said", "app")} for each in FIREWALL["names"]}
        reason = "The storage box backs up the photos."
        new = {**was, "name": _ADDED, "source": ends["nas"], "ports": [2283], "reason": reason}
        # Typed without its full stop, which HQ adds.
        typed = reason.removesuffix(".")
        return SET, {"server": MACHINE, "source": "nas", "target": "immich", "reason": typed}, [*paths, new]
    ends = {"source": was["source"]["name"], "target": was["target"]["name"], "reason": was["reason"]}
    now = [{**each, "ports": [2284]} if each is was else each for each in paths]
    return SET, {**named, **ends, "protocols": was["protocols"], "ports": [2284]}, now


def _recap(at: str, host: str = MACHINE) -> dict[str, Any]:
    recap = {"host": host, "revision": automation.NEWEST_HEAD, "ok": 40, "changed": 2, "unreachable": 0, "failed": 0}
    name, change, words = _said(at)
    return {
        **recap,
        "changes": [{"change": change, "name": name, "said": words}],
        "only": "Firewall",
        "plays": ["Firewall"],
    }


def _lands(head: str, subject: str, *recaps: dict[str, Any], ago: int, **files: str) -> None:
    ended = automation.previewed(_RULES, *recaps)
    automation.head_lands(head, subject, ended, ago=timedelta(minutes=ago), files={_LIST: "", **files})


def _listed(file: str, paths: list[dict[str, Any]]) -> None:
    """The machine's list as git holds it: ``file`` by its object, and ``paths``."""

    files = [{**each, "object": file} if each["path"] == _LIST else each for each in FIREWALL["files"]]
    held = {**FIREWALL, "files": files, "paths": paths}
    amend(REPOSITORY_KIND, change={"firewalls": [held]}, repository=automation.SOURCE_REPOSITORY)


def _taken_back(person: Any) -> None:
    """The change undone in HQ before a preview of it came."""

    was = next(each for each in FIREWALL["paths"] if each["name"] == PATH)
    ends = {"source": was["source"]["name"], "target": was["target"]["name"], "reason": was["reason"]}
    sends = {"server": MACHINE, "name": PATH, **ends, "ports": was["ports"], "protocols": was["protocols"]}
    with frozen(timezone.now() - timedelta(minutes=8)) as clock:
        automation.pressed(SET, sends, person=person, key="example-path-undone")
        clock.shift(timedelta(seconds=9))
        _merges(_BY_HAND, _NUMBER + 1)
    _listed(next(each["object"] for each in FIREWALL["files"] if each["path"] == _LIST), FIREWALL["paths"])


def _merges(commit: str, number: int) -> None:
    """The controller's report of the save that waits, merged as pull request ``number``."""

    url = f"https://github.com/{automation.SOURCE_REPOSITORY}/pull/{number}"
    merged = {"at": timezone.now().isoformat(), "number": number, "url": url, "commit": commit}
    doors.settled(("github.firewall_path", "save"), {"merged": merged, "commit": commit})


def changed(owner: Any, at: str) -> None:
    """The path pressed by ``owner`` minutes ago, or asked for by the agent,
    and left as ``at`` says: applied, undone, or waiting for the one reason it names."""

    person, agent, _ = automation.askers(owner)
    automation.heads_in_sync(person)
    command, asked, paths = _asks(at)
    by_hand = {_LIST: hexed(_LIST, "by hand", length=40)}
    if at == "behind":
        # The list was changed by hand before, which no machine has.
        _listed(by_hand[_LIST], FIREWALL["paths"])
        _lands(_BY_HAND, "Say why the photos are open", _recap(at), ago=20, **by_hand)
    with frozen(timezone.now() - timedelta(minutes=12)) as clock:
        if at.startswith("agent"):
            with doors.mcp():
                ran = run_capability(command, asked, principal=agent, idempotency_key="example-path")
                doors.held(ran)
            if at == "agent-asked":
                return
            held = doors.done(ran)["approval"]["id"]
            automation.pressed(APPROVE, {"approval_id": held}, person=person, key="example-path-approved")
        elif at == "unapproved":
            with doors.seeding("hq"):
                doors.done(run_capability(command, asked, principal=cli_principal(), idempotency_key="example-path"))
        else:
            automation.pressed(command, asked, person=person, key="example-path")
        clock.shift(timedelta(seconds=9))
        _merges(_HEAD, _NUMBER)
    file = hexed(_LIST, "changed", length=40)
    _listed(file, paths)
    recaps = [_recap(at)]
    if at in ("waits", "git-moved", "rejected", "undone"):
        del recaps[0]["only"], recaps[0]["plays"]
    if at == "two-paths":
        name, change, words = _said("added")
        recaps[0]["changes"].append({"change": change, "name": name, "said": words})
    if at in ("other-machine", "not-told"):
        recaps.append(_recap(at, EDGE))
    if at == "not-told":
        del recaps[1]["changed"]
    also = {automation.HOST_ROLE: hexed("host role", "changed", length=40)} if at == "other-file" else {}
    does = {"added": "Add", "removed": "Remove"}.get(at, "Change")
    into = {"added": "to", "removed": "from"}.get(at, "in")
    subject = f"{does} {_said(at)[0]} {into} {MACHINE}'s firewall (#{_NUMBER})"
    if at == "waiting":
        automation.scan_waits(owner, _HEAD, subject)
        return
    if at == "taken-back":
        _taken_back(person)
        return
    _lands(_HEAD, subject, *recaps, ago=10, **{_LIST: file, **also})
    if at == "git-moved":
        # The path again, by hand: the preview names it alone, and it is no change of the person's.
        _lands(_BY_HAND, "Open the photos on another port", _recap(at), ago=2, **by_hand)
    if at == "undone":
        _listed(next(each["object"] for each in FIREWALL["files"] if each["path"] == _LIST), FIREWALL["paths"])
        ago = timedelta(minutes=2)
        automation.head_lands(_BY_HAND, "Revert the photos' port", automation.HOST_IN_SYNC, ago=ago, files={})
    if at == "rejected":
        automation.reject_preview(person, "The photos stay on the port they have.")
