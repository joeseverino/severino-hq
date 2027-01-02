"""What the walk of every workflow draws from: the heads and checks GitHub
reads, what a worker's report says of a run, and the orders each walk opens on."""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha1

from hq.domains.control_plane.models import OperationRequest
from hq.platform.core.example_estate.names import FORMS
from hq.platform.core.isolation_testing import Process
from hq.platform.core.testing import thrown_away

from ..github_estate_testing import check_runs
from .procedures import APP as ELSEWHERE, BACK, HOST_APPLY, MACHINE, READY
from .test_app_update_approval import APPLY, receipt

HEAD, MOVED, MERGED = "f" * 40, "e" * 40, "c" * 40
CHECKS = {
    "passing": check_runs(scan="success"),
    "running": check_runs(scan=""),
    "failing": check_runs(scan="failure"),
}
# The heads of the playbooks' branch HQ reads, each changing the file the previewed playbook runs.
HEADS = ("a" * 40, "b" * 40)

# The commit the machine is at as each walk opens, which changes nothing there, and the one path of its firewall.
ROOT = "d" * 40
PATH = "app-door"
_LIST = f"firewall/{MACHINE}/paths.yml"
_ENDS = {"tailnet": (True, False, []), "app": (False, True, [8080])}

# The one name the machine's Caddy may serve. The other's serves none.
SITE = "app.example.com"

# A held request's decisions, which a row offers beside each other as its one next action.
DECISIONS = ("approval.approve", "approval.reject")
# The press that turns a waiting preview down, which a row offers beside the one that applies it.
REJECT_PREVIEW = "automation.run.reject"

# When the machine's restart flag was written: one waiting period, one restart.
SINCE = "2026-01-01T03:00:00Z"


def stamp(moment) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _boot(now, long_ago: bool) -> dict:
    """What a check of the machine's start states: up a minute, or since long before its flag."""

    up = timedelta(days=400) if long_ago else timedelta(minutes=1)
    boot = {"system_state": "running", "came_back": True, "units_failed": [], "oom_kills": 0}
    return {"readings": {MACHINE: {"host.boot": [{**boot, "uptime_seconds": int(up.total_seconds())}]}}}


def recap(changed: int) -> dict:
    """What a play states it changed on the machine, or would in check mode, and nothing on the other."""

    ran = {"ok": 9, "unreachable": 0, "failed": 0}
    here, there = {"host": MACHINE, "changed": changed}, {"host": ELSEWHERE, "changed": 0, "changes": []}
    return {"readings": {MACHINE: {"host.recap": [here | ran, there | ran]}}}


def line(site: dict | None) -> str:
    """What a server compares of a site, its note aside; "" for none."""

    return f"{site['snippet']} {site['name']} {site['upstream']}" if site else ""


class Git:
    """The playbooks' repository: each commit by the one before it, its files
    by the name git gives their content, and each path of the machine's firewall."""

    def __init__(self):
        held = {
            "source": "tailnet",
            "target": "app",
            "ports": [8080],
            "protocols": ["tcp"],
            "reason": "People open it.",
        }
        self.commits, self.tip = {}, ""
        # The folder each server's Caddy takes its sites from: its Caddyfile, and the machine's sites.
        self.caddyfiles, self.sites = dict.fromkeys((MACHINE, ELSEWHERE), "1" * 40), {}
        for sha in (*HEADS, ROOT):
            self.tip = ""
            self.lands({PATH: {"name": PATH, **held}}, sha, sha)

    def lands(self, paths, others="", sha="") -> str:
        """A commit on the tip that leaves the list as ``paths`` say and, where it says, the ``others``."""

        others = others or self.commits[self.tip][1][HOST_APPLY.playbook]
        files = {_LIST: sha1(json.dumps(paths).encode(), usedforsecurity=False).hexdigest()}
        files |= dict.fromkeys((HOST_APPLY.playbook, "compose/app/compose.yaml"), others)
        sha = sha or f"{len(self.commits):040x}"
        self.commits[sha] = (self.tip, files, paths)
        self.tip = sha
        return sha

    @property
    def folders(self) -> dict[str, dict[str, str]]:
        """Each server's folder's two files, by the name git gives their content."""

        return {
            server: {
                "caddyfile": caddyfile,
                "sites": sha1(json.dumps(self.sites_of(server)).encode(), usedforsecurity=False).hexdigest(),
            }
            for server, caddyfile in self.caddyfiles.items()
        }

    def sites_of(self, server: str) -> dict:
        return self.sites if server == MACHINE else {}

    def waits_for(self, server: str, caddyfile: str, stood: dict) -> str:
        """What a server that runs ``caddyfile`` and serves ``stood`` waits to have approved: the folder's
        Caddyfile, and the site where its line goes or changes; "" where it waits for neither."""

        moved, was, now = self.caddyfiles[server], line(stood.get(SITE)), line(self.sites_of(server).get(SITE))
        if was and was != now:
            return sha1(f"{moved} {was} {now}".encode(), usedforsecurity=False).hexdigest()
        return moved if moved != caddyfile else ""

    def before(self, sha: str) -> str:
        return self.commits[sha][0]

    def files(self, sha: str) -> dict[str, str]:
        return self.commits[sha][1]

    def paths(self, sha: str) -> dict[str, dict]:
        return self.commits[sha][2]

    def holding(self, sha: str) -> set[str]:
        """Each commit ``sha`` holds, itself among them."""

        held = set()
        while sha:
            held.add(sha)
            sha = self.before(sha)
        return held

    def after(self, sha: str) -> list[str]:
        """Each commit that holds ``sha``, itself among them."""

        return [each for each in self.commits if sha in self.holding(each)]

    def changed(self, sha: str, change: dict) -> dict[str, dict]:
        """The paths of ``sha`` once ``change``, a save's, is made to them."""

        name = (change["was"] or change["now"])["name"]
        left = {each: path for each, path in self.paths(sha).items() if each != name}
        return left | ({name: change["now"]} if change["now"] else {})

    def recap(self, had: str, sha: str, ending: str) -> dict:
        """What the playbook states of the machine at ``had`` as it is run at
        ``sha``: of an update's merge nothing ``otherwise``, which may change the setup and not the machine."""

        if ending == "otherwise" and sha == MERGED and self.paths(had) == self.paths(sha):
            return recap(0)
        moved = {path for path, named in self.files(sha).items() if self.files(had)[path] != named}
        was, now = self.paths(had), self.paths(sha)
        does = {
            name: "changed" if name in was and name in now else "added" if name in now else "removed"
            for name in was | now
        }
        named = [
            {"name": each, "change": does[each], "said": "A path."} for each in does if was.get(each) != now.get(each)
        ]
        here, there = recap(len(moved))["readings"][MACHINE]["host.recap"]
        here |= {"revision": had, "changes": named}
        only = {"only": "Firewall", "plays": ["Firewall"]} if moved == {_LIST} else {}
        # It leaves out what the machine has.
        only |= {} if _LIST in moved else {"plays": ["Apps"]}
        return {"readings": {MACHINE: {"host.recap": [here | only, there]}}}

    @property
    def record(self) -> dict:
        """What HQ reads of it: its history, newest first, and the list at its tip."""

        ends = {name: {"name": name, "said": "", "app": name == "app"} for name in _ENDS}
        paths = [
            {**each, "leads": "in", "fixed": False, **{end: ends[each[end]] for end in ("source", "target")}}
            for each in self.paths(self.tip).values()
        ]
        listed = {"server": MACHINE, "fault": "", "files": [{"path": _LIST, "object": self.files(self.tip)[_LIST]}]}
        names = [
            {**ends[name], "asks": asks, "opens": opens, "ports": ports} for name, (asks, opens, ports) in _ENDS.items()
        ]
        return {
            "history": [
                {"sha": sha, "parents": [before] if before else [], "apps": ["app"] if sha in (*HEADS, MERGED) else []}
                for sha, (before, *_) in reversed(self.commits.items())
            ],
            # Another machine's list is there too, which no run of this one's plays or tells of.
            "firewalls": [
                {**listed, "paths": paths, "names": names},
                {"server": "example-other", "fault": "", "files": [], "paths": [], "names": []},
            ],
            "caddy_folders": [
                {
                    "server": server,
                    "files": files,
                    "snippets": ["app"],
                    "sites": [*self.sites_of(server).values()],
                    "fault": None,
                }
                for server, files in self.folders.items()
            ],
            "forms": FORMS,
        }


def _released() -> dict:
    return receipt(apps=[{"project": "app", "result": "ok", "changed": True}])


def said(run: OperationRequest, ending: str, now: datetime) -> dict:
    """What a worker's report of ``run`` says at ``now``, ended as ``ending``."""

    if ending == "task_failed":
        return {"ending": ending, "task": "Do what it does", "host": MACHINE}
    otherwise = ending == "otherwise"
    stated = {
        READY.id: {"message": f"{int(otherwise)} blocking and 1 delaying shutdown locks"},
        BACK.id: {"stated": _boot(now, otherwise)},
        APPLY: {"stated": _released()},
        # What its play would change, or did: nothing ``otherwise``.
        HOST_APPLY.id: {"stated": recap(int(not otherwise))},
    }.get(run.input["operation"], {})
    return {} if ending == "unstated" else stated


def restart_reading(stands: str, now: datetime) -> dict:
    """What a machine says of its restart at ``now``: its flag since ``SINCE``, a restart scheduled an hour on, or none."""

    reading = {"pending": stands != "none", "read_at": stamp(now)}
    if stands != "none":
        reading |= {"since": SINCE, "packages": ["linux-image-generic"]}
    if stands == "scheduled":
        reading |= {"scheduled_action": "reboot", "scheduled_at": stamp(now + timedelta(hours=1))}
    return reading


def altered(call):
    """``call`` naming something else in each thing it names, one at a time."""

    if isinstance(call, str):
        return ["example-forged"]
    return [
        {**call, field: ["example-forged"] if isinstance(value, list) else "example-forged"}
        for field, value in call.items()
    ]


def settled(sequence) -> bool:
    """Whether nothing is left to move: every step done, or one failed that no press of the person's takes on."""

    at = sequence.at
    return at is None or (at.standing.state == "failed" and sequence.next is None)


def disk_reading(full: bool, now: datetime) -> dict:
    """What a machine says of its disk at ``now``: nearly full, or with room."""

    gib = 1 << 30
    free = gib // 2 if full else 40 * gib
    return {"mount": "/", "free_bytes": free, "total_bytes": 64 * gib, "read_at": stamp(now)}


# The machine's one path changed by a person and saved, HQ having found the machine in sync before.
_IN_SYNC = (
    ("github_reads_the_playbooks_head", ROOT),
    ("worker_scans_the_head",),
    ("person_decides_the_scan", "automation.source.adopt"),
    # What the adoption has read again, then its preview.
    ("worker_arrives",),
    ("worker_reports_a_run", "succeeded"),
    ("worker_arrives",),
    ("worker_reports_a_run", "succeeded"),
)
_SAVED = (*_IN_SYNC, ("path_is_changed", "person", "port"), ("controller_saves_the_path", True))
# Its commit previewed.
_PREVIEWED = (("worker_scans_the_head",), ("worker_arrives",), ("worker_reports_a_run", "succeeded"))
# Its apply failed and the path taken out since, which waits for a person: the machine has neither list.
_NOT_ALONE = (
    *_SAVED,
    *_PREVIEWED,
    ("worker_arrives",),
    ("worker_reports_a_run", "task_failed"),
    ("path_is_changed", "agent", "remove"),
    ("person_decides", DECISIONS[1]),
    ("path_is_changed", "person", "remove"),
    ("controller_saves_the_path", True),
    *_PREVIEWED,
)


# A site published while its server's Caddyfile changed too, which waits for approval.
_PUBLISHED = (
    ("a_caddyfile_lands",),
    ("site_is_changed", "person", "publish"),
    # The server's own load of the Caddyfile, asked as it landed, then the site's.
    ("controller_publishes", "loads"),
    ("controller_publishes", "loads"),
)
# A site served since before a commit whose setup changes the machine, that has yet to be previewed.
_SET_UP = (
    *_IN_SYNC,
    ("site_is_changed", "person", "publish"),
    ("controller_publishes", "loads"),
    ("controller_settles_a_name",),
    ("a_commit_lands", "more"),
)
# That site approved, its name written, then taken out.
_TAKEN_OUT = (
    *_PUBLISHED,
    ("person_presses_the_first", "site:"),
    ("controller_publishes", "loads"),
    ("controller_settles_a_name",),
    ("site_is_changed", "person", "undo"),
    ("controller_publishes", "loads"),
    ("controller_settles_a_name",),
)

# A run that changes the machine ends, so HQ asks again by itself for what waits on its Caddyfile.
_ASKED_AGAIN = (
    ("person_runs_the_head",),
    ("worker_arrives",),
    ("worker_reports_a_run", "succeeded"),
    ("the_folder_is_read_again",),
)

# A form's workflow started, run, and the commit it left opened as a pull request.
_WRITTEN = (
    ("controller_writes_the_form", True),
    ("github_ends_a_run", "success"),
    ("controller_writes_the_form", True),
)

# Where an example opens: events of the walk's own, each with what it is given, in
# an order the walk alone seldom takes, so each promise is asked where it could break.
OPENINGS = {
    "nothing asked": (),
    "a head no person merged, previewed by a person's press": (
        *_IN_SYNC,
        ("a_merge_no_person_made_lands",),
        ("worker_scans_the_head",),
        ("person_presses_the_first", "head_apply:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a head whose branch comes back to it from one no person merged, applied twice": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        *_PREVIEWED,
        ("a_merge_no_person_made_lands",),
        ("worker_scans_the_head",),
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("person_presses_the_first", "head_apply:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "task_failed"),
        ("person_presses_the_first", "head_apply:"),
    ),
    "a form whose checks fail, pass when run again, and whose merge is then applied": (
        *_IN_SYNC,
        ("form_is_sent", "person"),
        *_WRITTEN,
        ("github_checks_the_form", "failing"),
        ("github_checks_the_form", "passing"),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        *_PREVIEWED,
        ("person_presses_the_first", "head_apply:"),
        *_PREVIEWED[1:],
    ),
    "an agent's form whose run failed, sent again by a person, which GitHub refuses": (
        ("form_is_sent", "agent"),
        ("person_decides", DECISIONS[0]),
        *_WRITTEN[:1],
        ("github_ends_a_run", "failure"),
        ("controller_writes_the_form", True),
        ("form_is_sent", "person"),
        ("controller_writes_the_form", False),
        ("time_passes", 25 * 60),
    ),
    "a form whose checks failed, sent again in place of it, whose merge GitHub refuses": (
        ("form_is_sent", "person"),
        *_WRITTEN,
        ("github_checks_the_form", "failing"),
        ("form_is_sent", "person"),
        *_WRITTEN,
        ("github_checks_the_form", "passing"),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("form_is_sent", "agent"),
    ),
    "a site approved and taken out, whose server's next load is cancelled": (
        *_TAKEN_OUT,
        ("a_caddyfile_lands",),
        ("person_cancels_the_publish",),
    ),
    "a site undone while its server's Caddyfile waits, and published again": (
        *_PUBLISHED,
        ("time_passes", 6 * 60),
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        ("person_presses_the_first", "site:"),
        ("controller_publishes", "loads"),
        ("site_is_changed", "person", "publish"),
        ("controller_publishes", "loads"),
    ),
    "a site undone once its Caddyfile was approved, before a worker loads it": (
        *_PUBLISHED,
        ("person_presses_the_first", "site:"),
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "unreachable"),
        ("time_passes", 16),
        ("controller_publishes", "loads"),
    ),
    "a site undone once its server's Caddyfile was put back in git": (
        *_PUBLISHED,
        ("the_caddyfile_goes_back", False),
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "loads"),
        # And again, as HQ's own ask, which serves it, is under way.
        *_PUBLISHED,
        ("the_caddyfile_goes_back", True),
        ("controller_takes_a_publish",),
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
    ),
    "a site served, taken out while the Caddyfile waits, and put back once that was": (
        ("site_is_changed", "person", "publish"),
        ("controller_publishes", "loads"),
        ("controller_settles_a_name",),
        ("a_caddyfile_lands",),
        ("site_is_changed", "person", "remove"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        ("the_caddyfile_goes_back", False),
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "loads"),
    ),
    "a Caddyfile approved while HQ's own load of its server is queued": (
        *_IN_SYNC,
        *_PUBLISHED[::2],
        *_ASKED_AGAIN,
        ("person_presses_the_first", "site:"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
    ),
    "a Caddyfile approved while HQ's own load of its server runs": (
        *_IN_SYNC,
        *_PUBLISHED[::2],
        *_ASKED_AGAIN,
        ("controller_takes_a_publish",),
        ("person_presses_the_first", "site:"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
    ),
    "a site changed by a merge alone, approved once and its note changed since": (
        *_SET_UP[len(_IN_SYNC) : -1],
        ("a_merge_changes_the_site", True),
        ("controller_publishes", "loads"),
        ("person_presses_the_first", "site:"),
        ("a_merge_changes_the_site", False),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        ("every_server_holds_git",),
    ),
    "a site's note changed beside a setup that is turned down, loaded with nobody's approval": (
        *_SET_UP,
        ("a_merge_changes_the_site", False),
        ("controller_publishes", "loads"),
        *_PREVIEWED,
        ("preview_is_rejected", "person"),
        ("the_folder_is_read_again",),
        ("controller_publishes", "loads"),
        ("every_server_holds_git",),
    ),
    "a commit's setup, one server's site and another's Caddyfile, applied as one": (
        *_SET_UP,
        ("a_merge_changes_the_site", True),
        ("a_caddyfile_lands", ELSEWHERE),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        *_PREVIEWED,
        ("person_applies_the_preview",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        # One server is out of reach at first.
        ("controller_publishes", "unreachable"),
        ("controller_publishes", "loads"),
        ("time_passes", 16),
        ("the_folder_is_read_again",),
        ("controller_publishes", "loads"),
        ("every_server_holds_git",),
    ),
    "a site whose Caddyfile is approved with a setup, and loaded by that alone": (
        *_IN_SYNC,
        ("a_commit_lands", "more"),
        *_PUBLISHED,
        *_PREVIEWED,
        ("person_applies_the_preview",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("controller_publishes", "loads"),
    ),
    "a site approved while HQ asks for it again by itself": (
        *_IN_SYNC,
        *_PUBLISHED,
        *_ASKED_AGAIN,
        ("controller_takes_a_publish",),
        ("person_presses_the_first", f"site:{SITE}"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        ("controller_settles_a_name",),
    ),
    "a site undone while HQ asks for it again by itself": (
        *_IN_SYNC,
        *_PUBLISHED,
        *_ASKED_AGAIN,
        ("site_is_changed", "person", "undo"),
        ("controller_publishes", "loads"),
        ("controller_publishes", "loads"),
        ("person_presses_the_first", "site:"),
        ("controller_publishes", "loads"),
    ),
    "a load cancelled while its server's Caddyfile still waits for approval": (
        ("a_caddyfile_lands",),
        ("controller_publishes", "loads"),
        ("a_caddyfile_lands",),
        ("person_cancels_the_publish",),
    ),
    "a site whose approved load is cancelled": (
        *_PUBLISHED,
        ("person_presses_the_first", "site:"),
        ("person_cancels_the_publish",),
        ("time_passes", 6 * 60),
        ("site_is_changed", "agent", "undo"),
        ("person_decides", DECISIONS[0]),
        ("controller_publishes", "loads"),
    ),
    "a site served, whose DNS work HQ never queued": (
        ("site_is_changed", "person", "publish"),
        ("controller_publishes", "forgets"),
        ("time_passes", 6 * 60),
    ),
    "a path changed by an agent, approved, applied by HQ, then rolled back and previewed again": (
        *_IN_SYNC,
        ("path_is_changed", "agent", "port"),
        ("person_decides", DECISIONS[0]),
        ("controller_saves_the_path", True),
        *_PREVIEWED,
        *_PREVIEWED[1:],
        ("person_rolls_back",),
        *_PREVIEWED[1:],
        ("person_previews_the_head",),
        *_PREVIEWED[1:],
    ),
    "a path whose head was run on another machine alone": (
        *_SAVED,
        ("worker_scans_the_head",),
        ("person_runs_the_head", (ELSEWHERE,)),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("time_passes", 6 * 60),
    ),
    "a path rolled back twice while its preview waits past its time, then changed by an agent": (
        *_SAVED,
        ("person_rolls_back",),
        ("worker_scans_the_head",),
        ("time_passes", 25 * 60),
        ("a_commit_lands", "more"),
        ("worker_arrives",),
        ("a_commit_lands", "more"),
        ("person_rolls_back",),
        # The second is cancelled, then the first ends too, which was never the second asked again.
        ("person_cancels_a_run",),
        ("worker_reports_what_hq_refuses",),
        # The request waits on, past when how the last change ended has been shown.
        ("path_is_changed", "agent", "port"),
        ("worker_arrives",),
        ("time_passes", 16),
    ),
    "a path applied, whose report HQ refuses, then its next head applied, which leaves out what the machine has": (
        *_SAVED,
        *_PREVIEWED,
        ("worker_arrives",),
        ("worker_reports_what_hq_refuses",),
        ("a_commit_lands", "more"),
        *_PREVIEWED,
        ("person_applies_the_preview",),
        *_PREVIEWED[1:],
    ),
    "a path saved, whose report HQ refuses": (
        *_IN_SYNC,
        ("path_is_changed", "person", "port"),
        ("controller_saves_the_path", True, "refuses"),
        ("path_is_changed", "person", "undo"),
    ),
    "a path HQ cannot put in words for git": (
        *_IN_SYNC,
        ("path_is_changed", "person", "port"),
        ("controller_saves_the_path", True, "breaks"),
    ),
    "a path whose apply is cancelled, its head then previewed again": (
        *_SAVED,
        *_PREVIEWED,
        ("person_cancels_a_run",),
        ("person_previews_the_head",),
        *_PREVIEWED[1:],
        ("path_is_changed", "person", "undo"),
    ),
    "a rollback asked while a path's preview runs, its head then turned down and previewed again": (
        *_IN_SYNC,
        ("path_is_changed", "agent", "remove"),
        *_SAVED[len(_IN_SYNC) :],
        *_PREVIEWED[:2],
        ("person_rolls_back",),
        *_PREVIEWED[2:],
        ("preview_is_rejected", "person"),
        *_PREVIEWED[1:],
        ("person_previews_the_head",),
        *_PREVIEWED[1:],
    ),
    "a path undone while its preview runs": (
        *_SAVED,
        *_PREVIEWED[:2],
        ("path_is_changed", "person", "undo"),
        *_PREVIEWED[2:],
        ("controller_saves_the_path", True),
        *_PREVIEWED,
    ),
    "a path undone while its apply waits its turn": (
        *_SAVED,
        *_PREVIEWED,
        ("path_is_changed", "person", "undo"),
        ("controller_saves_the_path", True),
        *_PREVIEWED,
    ),
    "a path previewed, its playbook then adopted anew and previewed no more": (
        *_NOT_ALONE,
        ("playbook_adopted_anew", HOST_APPLY.id),
        ("time_passes", 6 * 60),
    ),
    "a path previewed, a head without it then asked for and withdrawn": (
        *_NOT_ALONE,
        ("github_reads_the_playbooks_head", HEADS[1]),
        ("agent_asks_to_run_the_head",),
        ("worker_scans_the_head",),
        ("agent_withdraws",),
        ("time_passes", 6 * 60),
    ),
    "a path taken out and applied, then asked for again by an agent while that is still shown": (
        *_IN_SYNC,
        ("path_is_changed", "person", "remove"),
        ("controller_saves_the_path", True),
        *_PREVIEWED,
        *_PREVIEWED[1:],
        ("path_is_changed", "agent", "port"),
    ),
    "a path saved, whose preview comes late, and its playbook adopted anew before that starts": (
        *_SAVED,
        ("time_passes", 6 * 60),
        ("worker_scans_the_head",),
        ("person_runs_the_head",),
        ("playbook_adopted_anew", HOST_APPLY.id),
        ("time_passes", 25 * 60),
        ("worker_arrives",),
    ),
    "an agent's apply of a head and its run of the playbook there, applied by a person": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("agent_asks_to_run_the_head",),
        ("person_applies_the_preview",),
    ),
    "each preview applied from its own page: at no head, a head's, and one a newer head replaced": (
        ("person_previews_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_applies_the_preview",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("github_reads_the_playbooks_head", HEADS[1]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_applies_the_preview",),
    ),
    "a head applied by a person's own run of its playbook": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_runs_the_head",),
        ("person_applies_the_preview",),
    ),
    "a head whose apply failed, then its playbook run at a commit that changes none of it": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_applies_the_preview",),
        ("worker_arrives",),
        ("worker_reports_a_run", "task_failed"),
        ("person_runs_the_playbook_at", HEADS[1]),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a head whose apply failed, then its playbook gone from its repository": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_applies_the_preview",),
        ("worker_arrives",),
        ("worker_reports_a_run", "task_failed"),
        ("playbook_leaves_its_repository",),
        ("playbook_comes_back",),
    ),
    "a run that failed, asked again": (
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("worker_reports_a_run", "task_failed"),
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a merge refused": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("person_presses_the_first",),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("time_passes", 16),
    ),
    # Its pull request is unread past its reading's age as the merge's controller goes quiet.
    "a merge whose controller went quiet while HQ read nothing": (
        ("github_reads_the_pull_request", "passing", HEAD),
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", False),
        ("person_presses_the_first", "app_update:"),
        ("time_passes", 25 * 60),
        ("controller_claims_the_merge",),
        ("time_passes", 16),
    ),
    "an agent's update approved, merged and applied": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "an update that changes its machine's setup, released once that is applied": (
        *_IN_SYNC,
        ("github_reads_the_pull_request", "passing", HEAD),
        ("person_presses_the_first", "app_update:"),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("github_reads_the_merge_on_main",),
        ("github_reads_the_playbooks_head", MERGED),
        *_PREVIEWED,
        ("person_presses_the_first", "head_apply:"),
        *_PREVIEWED[1:],
        # What the adoption has read again, then the release.
        *_PREVIEWED[1:],
        *_PREVIEWED[1:],
        # Its container, last read before that, is read again a day later.
        ("portainer_reads_the_container", "old"),
        ("time_passes", 25 * 60),
        ("portainer_reads_the_container", "new"),
    ),
    "an update that changes its machine's setup, which changes nothing there": (
        *_IN_SYNC,
        ("github_reads_the_pull_request", "passing", HEAD),
        ("person_presses_the_first", "app_update:"),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("github_reads_the_merge_on_main",),
        ("github_reads_the_playbooks_head", MERGED),
        *_PREVIEWED[:-1],
        ("worker_reports_a_run", "otherwise"),
        *_PREVIEWED[1:],
        ("portainer_reads_the_container", "new"),
    ),
    "an agent's merge whose apply an error of HQ's own keeps from starting": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True, True),
    ),
    "an agent's merge whose playbook was adopted anew before it landed": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("playbook_adopted_anew", APPLY),
        ("controller_reports_the_merge", True),
    ),
    # The machine is unread past its reading's age with a restart left to schedule.
    "a restart that waited again while HQ read nothing": (
        ("machine_reads_its_restart", "waiting"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_schedule_the_restart",),
        ("machine_reads_its_restart", "none"),
        ("time_passes", 25 * 60),
        ("machine_reads_its_restart", "waiting"),
        ("agent_asks_to_schedule_the_restart",),
        ("worker_arrives",),
        ("time_passes", 25 * 60),
    ),
    "a restart whose machine went unread among other work": (
        ("machine_reads_its_restart", "waiting"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_schedule_the_restart",),
        ("machine_reads_its_restart", "none"),
        ("time_passes", 25 * 60),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_to_free_space",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("machine_reads_its_restart", "waiting"),
        ("agent_asks_a_run_no_workflow_takes",),
        ("person_runs_a_playbook_no_workflow_takes",),
        ("agent_asks_to_schedule_the_restart",),
        ("portainer_reads_the_container", "new"),
        ("worker_arrives",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("agent_asks_a_run_no_workflow_takes",),
        ("time_passes", 25 * 60),
    ),
    "a finding that came back, whose request is taken back": (
        ("machine_reads_its_disk", True),
        ("person_presses_the_first", "finding_run:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("time_passes", 16),
        ("machine_reads_its_disk", False),
        ("report_is_stored",),
        ("machine_reads_its_disk", True),
        ("agent_asks_to_free_space",),
        ("agent_withdraws",),
        ("time_passes", 16),
    ),
    "a run whose worker went quiet, ended by the next to arrive": (
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("time_passes", 6 * 60),
        ("report_is_stored",),
        ("worker_arrives",),
    ),
    "a run whose worker died with its end untold, given up on by another's claim": (
        ("person_runs_a_playbook_no_workflow_takes",),
        ("worker_arrives",),
        ("worker_dies_with_a_report", "succeeded"),
        ("time_passes", 16),
        ("worker_arrives",),
    ),
    "an update applied while HQ gave its run up": (
        ("agent_asks_to_approve", "agent", HEAD),
        ("person_decides", DECISIONS[0]),
        ("controller_claims_the_merge",),
        ("controller_reports_the_merge", True),
        ("worker_arrives",),
        ("time_passes", 16),
        ("hq_gives_up_lapsed_work",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a head applied, then the apps it changes released": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides", DECISIONS[0]),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "an approved apply of a head reported long after HQ gave it up, and its preview then not turned down": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides", DECISIONS[0]),
        ("worker_arrives",),
        ("time_passes", 16),
        ("hq_gives_up_lapsed_work",),
        ("time_passes", 61),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("preview_is_rejected", "person"),
        # Previewed again by a person, its playbook then adopted anew: HQ previews it no more, and a person may.
        ("person_previews_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_decides_the_scan", "automation.source.adopt"),
        ("person_presses_the_first", "head_apply:"),
    ),
    "a head's preview turned down while an agent's apply of it waits, its playbook then adopted anew": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("preview_is_rejected", "other_agent"),
        ("playbook_adopted_anew", HOST_APPLY.id),
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("person_runs_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "a head's preview turned down on its row, then a newer head": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("preview_is_rejected", "person"),
        ("time_passes", 16),
        ("github_reads_the_playbooks_head", HEADS[1]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_presses_the_first", "head_apply:"),
    ),
    "a head applied, which adopts what it changes, then its playbook adopted anew": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("person_presses_the_first", "head_apply:"),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("playbook_adopted_anew", HOST_APPLY.id),
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("person_runs_the_head",),
        ("github_reads_the_playbooks_head", HEADS[0]),
    ),
    "a head with nothing to apply, whose playbooks a person adopts from its row": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "otherwise"),
        ("person_presses_the_first", "head_apply:"),
        ("github_reads_the_playbooks_head", HEADS[0]),
    ),
    "a head's apply held, then its scan adopted on its own": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides_the_scan", "automation.source.adopt"),
        ("person_decides", DECISIONS[0]),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
    ),
    "an approved apply whose worker went quiet, then a newer head": (
        ("github_reads_the_playbooks_head", HEADS[0]),
        ("worker_scans_the_head",),
        ("worker_arrives",),
        ("worker_reports_a_run", "succeeded"),
        ("agent_asks_to_apply_the_preview",),
        ("person_decides", DECISIONS[0]),
        ("worker_arrives",),
        ("time_passes", 25 * 60),
        ("github_reads_the_playbooks_head", HEADS[1]),
        ("worker_scans_the_head",),
    ),
}


def walk_each(walk, openings: Mapping[str, tuple] = OPENINGS, at: int = 0) -> None:
    """Every opening of ``openings``, which are one up to ``at``, walked on
    from there by ``walk``: an event several open on happens, and is judged,
    once, and each way they part starts from where it left HQ."""

    onward: dict[tuple, dict[str, tuple]] = {}
    for name, events in openings.items():
        for event in events[at : at + 1]:
            onward.setdefault(event, {})[name] = events
    for (event, *given), sharing in onward.items():
        with _apart(walk) if len(onward) > 1 else nullcontext(), walk.test.subTest(openings=[*sharing]):
            getattr(walk, event)(*given)
            walk.promises_hold()
            walk_each(walk, sharing, at + 1)


@contextmanager
def _apart(walk) -> Iterator[None]:
    """What the block does to HQ, to this process and to what ``walk`` remembers, undone when it ends."""

    process, cookies, drawn = Process(), deepcopy(walk.test.client.cookies), dict(walk.drawn)
    remembered = deepcopy({name: held for name, held in vars(walk).items() if name not in walk.fixed})
    with thrown_away():
        yield
    process.hold()
    walk.drawn.clear()
    walk.drawn.update(drawn)
    walk.test.client.cookies = cookies
    vars(walk).update(remembered)
