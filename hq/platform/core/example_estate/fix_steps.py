"""The privileged thumbnailer's hardening fix carried by its one press, each
step through the path a real one takes: Fix pressed, its proposal opened by
the controller, its pull request read with its checks running, failed, or
passed and carried through the merge and the apply."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations import portainer
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND
from hq.domains.control_plane.provider_adapters import github as delivery

from . import automation, doors
from .names import BUILT, GITHUB, MACHINE, hexed
from .sweep import amend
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


def fixing(owner, at: str) -> None:
    """The thumbnailer's Fix pressed by ``owner`` and left as ``at`` says."""

    from hq.platform.application import app_update_open
    from hq.platform.application.capabilities import run_capability
    from hq.platform.application.refusal_status import refused
    from hq.platform.application.security import web_principal

    payload = {"address": f"{MACHINE}:{BUILT}", "check": "not-privileged"}
    with doors.page("command", name=app_update_open.FIX):
        answer = run_capability(
            app_update_open.FIX, payload, principal=web_principal(owner), idempotency_key="example-fix"
        ).answer
    if refused(answer):
        raise RuntimeError(f"The estate's Fix was refused: {answer}")
    _settled(("github.proposal", "propose"), {"number": _NUMBER, "head_sha": _COMMITTED, "committed": _COMMITTED})
    proposed = OperationRequest.objects.get(action=OperationRequest.Action.PROPOSE)
    pull = _pull(at, proposed.input["then"]["branch"])
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{APPS}", **pull})
    # As the sweep that stored the read does.
    with doors.controller("inventory"):
        app_update_open.fixes_due()
    if at != APPLIED:
        return
    _settled(("github.pull_request", "merge"), {"merge_sha": _MERGED})
    _taken(OperationRequest.objects.get(action=OperationRequest.Action.RUN, input__parameters__revision=_MERGED))
    # Each GitHub deployment its run asked for, written by the controller.
    while _settled((delivery.DEPLOYMENT_KIND, "reconcile"), {}):
        pass
    # Read since: its pull request merged, and the container recreated as the fix leaves it.
    amend(PULL_REQUEST_KIND, change=lambda _each: None, number=_NUMBER)
    amend(portainer.RUNTIME_KIND, change={"privileged": False}, container=BUILT)


def _taken(run: OperationRequest) -> None:
    """``run`` claimed by name and finished: the worker's next claim may be another machine's run."""

    OperationRequest.objects.filter(pk=run.pk).update(
        state=OperationRequest.State.CLAIMED,
        claimed_by=automation.WORKER,
        claimed_at=timezone.now(),
        lease_expires_at=timezone.now() + automation.WORKING_LEASE,
    )
    run.refresh_from_db()
    automation.finished(run)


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


def _settled(claims: tuple[str, str], status: dict) -> bool:
    """The controller's claim of the operation ``claims`` names, reported done
    with ``status``; whether one waited."""

    from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation

    with doors.controller("claim"):
        claimed = claim_next_operation(doors.CONTROLLER, capabilities=(claims,))["operation"]
    if claimed is None:
        return False
    generation = OperationRequest.objects.get(pk=claimed["id"]).input["generation"]
    with doors.controller("report"):
        report_operation(
            claimed["id"],
            ControllerReport(success=True, observed_generation=generation, status=status),
            controller_id=doors.CONTROLLER,
        )
    return True
