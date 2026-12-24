"""An app update's way through its steps, as each seed leaves it: its
approval queued, refused, applying or applied on its host, and the Create PR of an
app Renovate holds, from its press to the pull request its run opened."""

from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.github import (
    DEPENDENCY_RUN_KIND,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
)
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters import github as delivery
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import inbound_testing
from hq.platform.application.images import ImageRef
from hq.platform.application.run_outcome import OUTCOME, Ending, ended_as
from hq.platform.core.audit import stamped

from . import docker, doors
from .automation import RELEASES, numbered
from .names import GITHUB, HQ, MACHINE, hexed, iso
from .sweep import amend, store
from .work import APPS, BUILT, HELD_APP, UPDATED_APP, app_update, check_run, held_branch, source_update, update_opened

# How the app update's approval ends in each seed that draws one: its merge
# waiting for the controller, its merge made and the apply refused, that and
# a commit merged since that leaves the app alone (its deployment one HQ
# refused to ask GitHub for), still applying, applied,
# or applied by a run that left its container on the release before, read
# from GitHub since; and still applying, its merge read beside an older pull
# request of the same app that Renovate has yet to rebase.
# The namespace of each approval's operations' ids, the same on every build.
_STEPS = uuid5(NAMESPACE_URL, "https://example.com/update-steps")
MERGING, NOT_APPLIED, APPLYING = "merging", "not-applied", "applying"
APPLIED, MERGED_SINCE, BEHIND = "applied", "not-applied-merged-since", "applied-behind"
BESIDE_STALE = "applying-beside-stale"
# Merged, its apply waiting behind the run on its machine.
APPLY_QUEUED = "apply-queued"
# Applied, its containers not read since, so its Health check waits on that read.
APPLIED_UNREAD = "applied-unread"
_UNDER_WAY = (APPLYING, BESIDE_STALE)
# The release the older pull request moves the updated app to.
_STALE_RELEASE = "2024.11.4"
# The approval's steps in the order each queues the next, and how long each
# waits for its worker and then takes.
_MERGE, _APPLY = range(2)
_CLAIMED, _TOOK = timedelta(seconds=5), timedelta(seconds=40)
# The steps a run stops on when the host refuses to start the pull.
_REFUSED = (
    ("Ask sudo whether the deploy login may start the pull unit", "ok", ""),
    ("Require sudo to let the deploy login start the pull unit", "failed", "sudo refuses to start the pull unit."),
)


def opened() -> None:
    """The updated app's newer release out, and Renovate's update to it open."""

    docker.update_out()
    update_opened()


def _applying(applied) -> None:
    """``applied`` taken by the playbook worker a minute ago and still running."""

    from hq.domains.control_plane.models import OperationRequest

    claimed = timezone.now() - timedelta(minutes=1)
    OperationRequest.objects.filter(pk=applied.pk).update(
        state=OperationRequest.State.CLAIMED,
        claimed_by="example-worker",
        claimed_at=claimed,
        completed_at=None,
        lease_expires_at=claimed + timedelta(seconds=1500),
        result={
            "events": [
                {
                    "host": MACHINE,
                    "task": "Pull the apps and start what changed",
                    "outcome": "started",
                    "message": "",
                    "warnings": [],
                    "data": "",
                }
            ]
        },
    )


def _moved_on(merged: str) -> None:
    """A commit merged after ``merged`` that changes none of the apps: the default branch's head moves alone."""

    amend(REPOSITORY_KIND, change={"head": {"sha": hexed("since", merged, length=40)}}, repository=f"example/{APPS}")


def _deployed(applied, merged: str, state: str, *, told: bool = False) -> None:
    """``applied``'s deployment to its machine on GitHub, as the apply asked
    for it and GitHub says it stands at ``state``: in the repository's read,
    or told by GitHub's deployment_status event since that read."""

    from hq.platform.application.work_runs import run_url

    repository, run = f"example/{APPS}", str(applied.pk)
    log = f"https://{HQ}{run_url(run)}"
    spec = {"repository": repository, "environment": MACHINE, "sha": merged, "run": run, "log_url": log}
    applied.refresh_from_db()
    asked = applied.claimed_at
    with stamped(lambda *_: {"created_at": asked}), doors.controller("report"):
        ManagedResource.objects.create(
            key=f"example-deployment-{APPS}-{MACHINE}", kind=delivery.DEPLOYMENT_KIND, spec={**spec, "state": state}
        )
    if told:
        inbound_testing.told(
            repository,
            "deployment_status.created",
            merged,
            {"environment": MACHINE, "run": run, "state": state, "url": log},
        )
        return
    deployment = {
        "environment": MACHINE,
        "sha": merged,
        "run": run,
        "state": state,
        "url": log,
        "created_at": asked.isoformat(),
    }
    amend(
        REPOSITORY_KIND,
        change=lambda each: {**each, "deployments": [deployment, *each.get("deployments", [])]},
        repository=repository,
    )


def _merged_on_main(update: dict, merged: str) -> None:
    """GitHub read after ``update`` merged as ``merged``: its pull request
    closed, and the default branch at that commit pinning what it moved."""

    amend(PULL_REQUEST_KIND, change=lambda _each: None, number=update["number"])
    pins = [
        {"path": file["path"], "service": image["service"], "image": image["after"]}
        for file, app in zip(update["files"], update["apps"], strict=False)
        for image in app["images"]
    ]
    amend(
        REPOSITORY_KIND,
        change=lambda each: {
            **each,
            "head": {"sha": merged},
            "compose_images": [*(each.get("compose_images") or ()), *pins],
            "builds": [{"app": app["app"], "commits": [merged]} for app in update["apps"] if not app["images"]],
        },
        repository=f"example/{APPS}",
    )


def _opened_by_last_run(update: dict) -> None:
    """Renovate's last finished run as the one that opened ``update``, its
    report naming the branch and the image it moves to until Renovate runs
    again, however long after the merge and the apply."""

    upgrades = [
        {"file": file["path"], "image": ref.name, "tag": ref.tag, "digest": ref.digest}
        for file, app in zip(update["files"], update["apps"], strict=False)
        for image in app["images"]
        if (ref := ImageRef.parse(image["after"])) is not None
    ]
    opened = {
        "repository": f"example/{APPS}",
        "branch": update["branch"],
        "result": "pr-created",
        "pull_request": update["number"],
        "upgrades": upgrades,
    }
    amend(DEPENDENCY_RUN_KIND, change=lambda run: {**run, "branches": [*run["branches"], opened]}, outcome="ok")


def _stale_pull() -> None:
    """Renovate's older pull request of the updated app, to a release before
    the one merged, its pin moved from what the default branch held before
    the merge."""

    update = app_update(APPS, number=56, newer={UPDATED_APP: _STALE_RELEASE})
    stale = {**update, "head": hexed("stale", APPS, length=40), "branch": f"renovate/{UPDATED_APP}-patch"}
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{APPS}", **stale})


def _stopped() -> None:
    """The updated app's container as HQ read it after its apply failed: stopped."""

    amend(CONTAINER_KIND, change={"state": "exited", "status": "Exited (1) 4 minutes ago"}, name=UPDATED_APP)


def _paired(update: dict) -> dict:
    """``update``'s pull request moving the app Renovate holds too, as one
    pull request may move two apps, so each step is a step of both."""

    other = app_update(APPS, HELD_APP)
    moved = {"files": [*update["files"], *other["files"]], "apps": [*update["apps"], *other["apps"]]}
    amend(PULL_REQUEST_KIND, change={**moved, "changed_files": len(moved["files"])}, number=update["number"])
    return {**update, **moved}


def approval(owner, ended: str, *, paired: bool = False, built: bool = False) -> None:
    """The open app update approved and ended as ``ended`` says, each step
    queued as its approval queues it and ended as its worker leaves it;
    given ``paired``, its pull request moves a second app (``_paired``);
    given ``built``, it is the update of an image its host builds, which
    pins none and which GitHub squashes into a commit of its own."""

    with numbered(_STEPS):
        _approval(owner, ended, paired=paired, built=built)


def _pull_stated(app: str, revision: str, image: str = "") -> dict:
    """What the applier states once it released ``app`` at ``revision``, on
    ``image`` where a registry publishes it: it, and
    each other app its machine releases left as it ran."""

    release = {"project": app, "service": app, "image": image, "result": "ok", "changed": True, "health": "healthy"}
    left = ({**each, "changed": False} for each in RELEASES if each["project"] != app)
    receipt = {"revision": revision, "last_attempt": revision, "ok": True}
    return {
        OUTCOME: ended_as(Ending.SUCCEEDED),
        "stated": {"readings": {MACHINE: {"apps.receipt": [receipt], "apps.pull": [release, *left]}}},
    }


def _approval(owner, ended: str, *, paired: bool, built: bool) -> None:

    from hq.domains.control_plane.models import OperationRequest
    from hq.platform.application.app_update_approval import APPROVE, applier
    from hq.platform.application.app_update_deployments import UNNAMED
    from hq.platform.application.app_update_flow import UPDATE
    from hq.platform.application.app_updates import app_updates
    from hq.platform.application.automation_runs import resource_key
    from hq.platform.application.controller import release_anchor
    from hq.platform.application.instance_rows import close_ended
    from hq.platform.application.resource_operations import REFUSED, THEN, asked_fields, enqueue
    from hq.platform.application.security import web_principal

    update = source_update() if built else app_update(APPS)
    if paired:
        update = _paired(update)
    repository = f"example/{APPS}"
    # The playbook the real approval applies with.
    manifest = applier()
    updates = [each for each in app_updates() if (each.repository, each.number) == (repository, update["number"])]
    applies = {"operation": manifest.id, "revision": manifest.revision, "hosts": [MACHINE]}
    # The step the real approval files its merge as.
    filed = UPDATE.flow(updates[0].pull_request, hands=applies)
    events = [
        {"host": MACHINE, "task": task, "outcome": outcome, "message": said, "warnings": [], "data": ""}
        for task, outcome, said in _REFUSED
    ]
    # The press five minutes ago, and each step after it queued a minute after the one before.
    pressed = timezone.now() - timedelta(minutes=5)
    queued = {step: pressed + timedelta(minutes=step) for step in (_MERGE, _APPLY)}

    def queue(resource, action, asked, step, flow=filed):
        """``asked`` queued as the person's press of Approve on the web."""

        fields = asked_fields(web_principal(owner), reason="", generation=resource.generation, **asked)
        stamp = {"created_at": queued[step], "user": owner}
        with stamped(lambda *_: stamp), doors.page("command", name=APPROVE):
            operation, _ = enqueue(action, lambda: (resource, fields), flow=flow)
        return operation

    def dated(operation, step, **finished):
        """``operation`` as queued at ``step``'s time, and claimed and ended as its worker leaves it."""

        claimed = queued[step] + _CLAIMED
        times = {"claimed_at": claimed, "completed_at": claimed + _TOOK} if finished.get("state") != "queued" else {}
        OperationRequest.objects.filter(pk=operation.pk).update(
            created_at=queued[step], updated_at=claimed + _TOOK, **times, **finished
        )

    if built:
        # The release its machine runs, which an apply before this one brought.
        before = hexed("before", APPS, length=40)
        asked = {**applies, "parameters": {"revision": before}}
        run = queue(ManagedResource.objects.get(key=resource_key(manifest.id)), "run", asked, _MERGE, flow=None)
        long_ago = queued[_MERGE] - timedelta(days=9)
        stated = {"created_at": long_ago, "completed_at": long_ago + _TOOK, "result": _pull_stated(BUILT, before)}
        OperationRequest.objects.filter(pk=run.pk).update(state="succeeded", **stated)
    # Declared by the press that approves it.
    with stamped(lambda *_: {"created_at": queued[_MERGE], "user": owner}), doors.page("command", name=APPROVE):
        pull = ManagedResource.objects.create(
            key=f"pull-request-{APPS}-{update['number']}",
            kind=delivery.PULL_REQUEST_KIND,
            spec={"repository": repository, "number": update["number"], "head_sha": update["head"]},
        )
    merge = queue(pull, "merge", {"head_sha": update["head"]}, _MERGE)
    if ended == MERGING:
        return
    merged = hexed("merged", APPS, length=40)
    # The controller reports the merge made, and its report queues the apply
    # as the real one does (``resource_operations.follow``): the approver's,
    # in the chain the press began.
    with stamped(lambda *_: {"created_at": queued[_APPLY]}):
        doors.settled(("github.pull_request", "merge"), {"merge_sha": merged})
    dated(merge, _MERGE)
    merge.refresh_from_db()
    applied = OperationRequest.objects.get(pk=merge.result[THEN]["run"])
    if ended == APPLY_QUEUED:
        dated(applied, _APPLY, state="queued")
        _merged_on_main(update, merged)
    else:
        failed = ended in (NOT_APPLIED, MERGED_SINCE)
        refused = {THEN: {REFUSED: UNNAMED}} if ended == MERGED_SINCE else {}
        dated(
            applied,
            _APPLY,
            state="failed" if failed else "succeeded",
            result={"message": "A task failed.", "events": events, **refused}
            if failed
            else _pull_stated(BUILT, merged)
            if built
            else _pull_stated(UPDATED_APP, merged, update["apps"][0]["images"][0]["after"]),
        )
        if built and ended == APPLYING:
            _merged_on_main(update, merged)
        _ended_as(ended, applied, update, merged, refused=bool(refused), built=built)
    # Ended as the controller's report ends it.
    with doors.controller("report"):
        release_anchor(merge)
    with doors.controller("sweep"):
        close_ended()
    if ended == APPLIED_UNREAD:
        # Its apply ended just now, after HQ last read its containers.
        OperationRequest.objects.filter(pk=applied.pk).update(completed_at=timezone.now(), updated_at=timezone.now())


def _ended_as(ended: str, applied, update: dict, merged: str, *, refused: bool, built: bool) -> None:
    """What was read after ``applied`` ended as ``ended`` says."""

    failed = ended in (NOT_APPLIED, MERGED_SINCE)
    if ended in _UNDER_WAY:
        _applying(applied)
    if ended == APPLIED and not built:
        # Read after its apply, the container runs what the pull request pins.
        (image,) = (each["after"] for app in update["apps"] for each in app["images"])
        docker.recreated(UPDATED_APP, image)
        _opened_by_last_run(update)
    # GitHub's events make the read that holds the merge long before an apply ends.
    if ended != APPLYING:
        _merged_on_main(update, merged)
    if ended == BESIDE_STALE:
        _stale_pull()
    if failed and not built:
        _stopped()
    if ended == MERGED_SINCE:
        _moved_on(merged)
    # GitHub's event tells of the apply under way before any read holds it.
    if not refused:
        _deployed(
            applied,
            merged,
            "in_progress" if ended in _UNDER_WAY else "failure" if failed else "success",
            told=ended in _UNDER_WAY,
        )


# How the Create PR of the app Renovate holds stands, by the seed that leaves it so.
ASKED, RUNNING, FAILED, OPENED = "asked", "running", "failed", "opened"
# What each run the seeds leave reported, after the press.
_RAN = {RUNNING: "handed_off", FAILED: "failed", OPENED: "ok"}
# The exit code root reports with each, none while the run has not finished.
_EXITED = {RUNNING: None, FAILED: 1, OPENED: 0}


def opening(owner, at: str) -> None:
    """The app Renovate holds, its Create PR pressed and left as ``at`` says:
    its run asked, taken and running, failed, or ended having opened the
    app's pull request."""

    from hq.platform.application.capabilities import run_capability
    from hq.platform.application.refusal_status import refused
    from hq.platform.application.security import web_principal

    payload = {"repository": f"example/{APPS}", "app": HELD_APP}
    answer = run_capability("app_update.open", payload, principal=web_principal(owner), idempotency_key="example-open")
    if refused(answer.answer):
        raise RuntimeError(f"The estate's Create PR was refused: {answer.answer}")
    if at == ASKED:
        return
    opened = {**held_branch(), "result": "pr-created", "pull_request": 61}
    # The run after the morning's, beside it: its branch stands until a run ends ok.
    store(
        DEPENDENCY_RUN_KIND,
        *ProviderInventory.objects.get(kind=DEPENDENCY_RUN_KIND).records,
        {
            "owner": "example",
            "repositories": [f"example/{APPS}"],
            "outcome": _RAN[at],
            "exit_code": _EXITED[at],
            "started_at": iso(),
            "finished_at": None if at == RUNNING else iso(),
            "branches": [opened] if at == OPENED else [],
        },
    )


def checks_running() -> None:
    """The open app update's head checked again: one check passed, one
    queued when it was read, and running since, as GitHub's job event told
    HQ after the read."""

    queued = {**check_run("scan", "", timedelta(minutes=2)), "status": "queued", "started_at": None}
    running = {
        "checks": {"state": "pending", "total": 2, "failing": [], "running": 1, "names": ["validate", "scan"]},
        "check_runs": [check_run("validate", "success", timedelta(minutes=3), seconds=58), queued],
    }
    update = app_update(APPS)
    amend(PULL_REQUEST_KIND, change=running, number=update["number"])
    inbound_testing.told(
        f"example/{APPS}",
        "workflow_job.in_progress",
        update["head"],
        {
            "name": "scan",
            "status": "in_progress",
            "conclusion": "",
            "started_at": iso(timedelta(minutes=1)),
            "completed_at": None,
            "url": queued["url"],
        },
    )


def checks_failed(*, refused: bool = False) -> None:
    """The open app update's head checked again: validate passed, and scan
    failed with nothing in its log that says why, or, ``refused``, annotated
    as an image scan words a new image that brings fixable findings its old
    pin lacked."""

    update = app_update(APPS)
    (image,) = (each["after"] for app in update["apps"] for each in app["images"])
    stated = f"{image} adds fixable HIGH or CRITICAL findings its old pin lacked: CVE-2026-0001 in libexample"
    annotations = [{"level": "failure", "message": stated}] if refused else []
    failed = {
        "checks": {
            "state": "failure",
            "total": 2,
            "failing": ["scan"],
            "running": 0,
            "names": ["validate", "scan"],
            "failures": {
                "scan": {
                    "step": "Scan",
                    "error": "Process completed with exit code 1.",
                    "log": [],
                    "annotations": annotations,
                }
            },
        },
        "check_runs": [
            check_run("validate", "success", timedelta(hours=1), seconds=58),
            check_run("scan", "failure", timedelta(hours=1), seconds=131),
        ],
    }
    amend(PULL_REQUEST_KIND, change=failed, number=update["number"])
