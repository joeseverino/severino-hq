"""The privileged thumbnailer's hardening fix carried by its one press, each
step through the path a real one takes: Fix pressed, its proposal opened by
the controller, its pull request read with its checks running, failed, or
passed and carried through the merge and the apply."""

from datetime import timedelta
from functools import partial

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations import portainer
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND

from . import automation, doors
from .names import BUILT, GITHUB, MACHINE, hexed
from .sweep import amend, containers_read
from .update_steps import Passes, applied, merge_made
from .work import APPS, app_update, check_run

CHECKING, CHECKS_FAILED, APPLIED = "checking", "checks-failed", "applied"
# The pull request the proposal opens, and the commit HQ makes on its branch.
_NUMBER = 64
_COMMITTED = hexed("fix", BUILT, length=40)
_MERGED = hexed("fix-merged", BUILT, length=40)
# Its checks as each read finds them.
_CHECKS = {
    CHECKING: {"state": "pending", "total": 2, "failing": [], "running": 1, "names": ["validate", "scan"]},
    CHECKS_FAILED: {"state": "failure", "total": 2, "failing": ["scan"], "running": 0, "names": ["validate", "scan"]},
    APPLIED: {"state": "success", "total": 2, "failing": [], "running": 0, "names": ["validate", "scan"]},
}
# How its scan check ends in each, still running where "".
_SCAN = {CHECKING: "", CHECKS_FAILED: "failure", APPLIED: "success"}


# How long its first steps take: the proposal opened, and its checks run.
_PROPOSED, _CHECKED = timedelta(seconds=6), timedelta(minutes=4)


def fixing(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """The thumbnailer's Fix pressed by ``owner`` and left as ``at`` says,
    each step's length said to ``passes``, which a held clock moves on by."""

    from hq.platform.application import app_update_open
    from hq.platform.application.instance_rows import named_by
    from hq.platform.application.security import web_principal

    payload = {"address": f"{MACHINE}:{BUILT}", "check": "not-privileged"}
    automation.pressed(app_update_open.FIX, payload, person=web_principal(owner), key="example-fix")
    proposal = {"number": _NUMBER, "head_sha": _COMMITTED, "committed": _COMMITTED}
    doors.settled(("github.proposal", "propose"), proposal, works=partial(passes, _PROPOSED))
    proposed = OperationRequest.objects.get(action=OperationRequest.Action.PROPOSE)
    pull = _pull(at, named_by(proposed)["branch"])
    passes(_CHECKED)
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{APPS}", **pull})
    # As the sweep that stored the read does.
    with doors.controller("inventory"):
        app_update_open.fixes_due()
    if at != APPLIED:
        return
    applied(merge_made(_MERGED, passes), automation.released(BUILT, _MERGED), passes)
    containers_read()
    # Read since: its pull request merged, and the container recreated as the fix leaves it.
    amend(PULL_REQUEST_KIND, change=lambda _each: None, number=_NUMBER)
    amend(portainer.RUNTIME_KIND, change={"privileged": False}, container=BUILT)


def _pull(at: str, branch: str) -> dict:
    """The pull request the proposal opened from ``branch``, as GitHub lists
    it with its checks as ``at`` leaves them."""

    module = {"status": "modified", "additions": 1, "deletions": 1, "app": BUILT}
    return app_update(APPS, BUILT, _NUMBER, {BUILT: ""}) | {
        "title": f"Not privileged: {BUILT}",
        "head": _COMMITTED,
        "branch": branch,
        "files": [{**module, "path": f"compose/{BUILT}/compose.yaml"}],
        "changed_files": 1,
        "apps": [{"app": BUILT, "read": True, "images": []}],
        "checks": _CHECKS[at],
        "check_runs": [
            check_run("validate", "success", timedelta(minutes=4), seconds=58),
            check_run("scan", _SCAN[at], timedelta(minutes=3), seconds=131),
        ],
    }
