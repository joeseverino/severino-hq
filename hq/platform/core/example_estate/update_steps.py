"""An app update's way through its steps, as each seed leaves it: its
approval queued, refused, applying or applied on its host, and the Create PR of an
app Renovate holds, from its press to the pull request its run opened."""

from collections.abc import Callable
from datetime import timedelta
from functools import partial
from uuid import NAMESPACE_URL, uuid5

from django.test import override_settings
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import (
    DEPENDENCY_RUN_KIND,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
)
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND
from hq.domains.control_plane.provider_adapters import github as delivery
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application import inbound_testing, reading_due, sweep_verdict
from hq.platform.application.app_update_approval import APPROVE
from hq.platform.application.app_update_open import OPEN
from hq.platform.application.app_updates import head_of
from hq.platform.application.derivation_testing import TICK, frozen
from hq.platform.application.images import ImageRef
from hq.platform.application.instance_rows import close_ended
from hq.platform.application.reading_due import Reach
from hq.platform.application.run_outcome import Ending
from hq.platform.application.security import web_principal

from . import automation, docker, doors
from .automation import numbered
from .names import GITHUB, HOME_STALE, HQ, hexed, iso
from .sweep import amend, containers_read, store
from .work import (
    APPS,
    BUILT,
    HELD_APP,
    UPDATED_APP,
    app_update,
    check_run,
    held_branch,
    landed,
    source_update,
    update_opened,
)

# How the app update's approval ends in each seed that draws one: its merge
# waiting for the controller, its merge made and the apply refused, that and
# a commit merged since that leaves the app alone (its deployment one HQ
# refused to ask GitHub for), still applying, applied,
# or applied by a run that left its container on the release before, read
# from GitHub since; and still applying, its merge read beside an older pull
# request of the same app that Renovate has yet to rebase.
MERGING, NOT_APPLIED, APPLYING = "merging", "not-applied", "applying"
APPLIED, MERGED_SINCE, BEHIND = "applied", "not-applied-merged-since", "applied-behind"
BESIDE_STALE = "applying-beside-stale"
# Merged, its apply waiting behind the run on its machine.
APPLY_QUEUED = "apply-queued"
# Applied, its containers not read since, so its Health check waits on that read.
APPLIED_UNREAD = "applied-unread"
# Every app released and running its release, and the pull's unit failed at a step after them.
UNIT_FAILED = "unit-failed"
# Released and running its release, and another app of the same pull failed.
PARTLY = "partly-released"
_UNDER_WAY = (APPLYING, BESIDE_STALE)
# The release the older pull request moves the updated app to.
_STALE_RELEASE = HOME_STALE
# The namespace of each approval's operations' ids, the same on every build.
_STEPS = uuid5(NAMESPACE_URL, "https://example.com/update-steps")
type Passes = Callable[[timedelta], None]
# How long each step takes: the merge made, the run claimed and done, and its
# deployment written; and how long after the last HQ read its machine again.
_MERGES, _APPLIES, _WRITES = timedelta(seconds=9), timedelta(minutes=4), timedelta(seconds=3)
_READ_SINCE = timedelta(minutes=1)
_PULLING = (("Pull the apps and start what changed", "started", ""),)
# How a run ends that the host refuses to start the pull for.
REFUSED = automation.Ended(
    Ending.TASK_FAILED,
    events=(
        ("Ask sudo whether the deploy login may start the pull unit", "ok", ""),
        ("Require sudo to let the deploy login start the pull unit", "failed", "sudo refuses to start the pull unit."),
    ),
)


def opened(app: str = UPDATED_APP) -> None:
    """``app``'s newer release out, and Renovate's update to it open."""

    docker.update_out()
    update_opened(app=app)


def _moved_on(merged: str) -> None:
    """A commit merged after ``merged`` that changes none of the apps: the default branch's head moves alone."""

    since = hexed("since", merged, length=40)
    amend(
        REPOSITORY_KIND,
        change=lambda each: {**each, **landed(each, since, "Say how the apps are applied")},
        repository=f"example/{APPS}",
    )


def merge_made(merged: str, passes: Passes) -> OperationRequest:
    """The merge the press queued made by the controller as ``merged``: the apply its report queued."""

    made = {"merge_sha": merged, "onto": head_of(f"example/{APPS}")}
    doors.settled(("github.pull_request", "merge"), made, works=partial(passes, _MERGES))
    return OperationRequest.objects.get(action=OperationRequest.Action.RUN, input__parameters__revision=merged)


def applied(run: OperationRequest, ended: automation.Ended | None, passes: Passes, *, site: str = HQ) -> None:
    """The apply ``run`` taken by its worker and reported as ``ended``, or
    still running given None, and each GitHub deployment it asked for written
    by the controller. HQ is reached at ``site``: with none, it can name no
    deployment, and refuses to ask."""

    written = partial(doors.settled, (delivery.DEPLOYMENT_KIND, "reconcile"), {}, works=partial(passes, _WRITES))
    with override_settings(SEVERINO_SITE_HOST=site):
        automation.started(run, _PULLING)
        written()
        if ended is not None:
            passes(_APPLIES)
            automation.finished(run, ended)
            written()


def _deployment_told() -> None:
    """GitHub's event of the update's deployment, standing as the controller asked for it."""

    for deployment in ManagedResource.objects.filter(kind=delivery.DEPLOYMENT_KIND):
        asked = deployment.spec
        said = {"environment": asked["environment"], "run": asked["run"], "state": asked["state"]}
        inbound_testing.told(
            asked["repository"], "deployment_status.created", asked["sha"], {**said, "url": asked["log_url"]}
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
            **landed(each, merged, update["title"], *(app["app"] for app in update["apps"])),
            "compose_images": [*(each.get("compose_images") or ()), *pins],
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
    amend(
        DEPENDENCY_RUN_KIND,
        change=lambda run: {
            **run,
            "branches": [*(each for each in run["branches"] if each["branch"] != opened["branch"]), opened],
        },
        outcome="ok",
    )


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


def approval(owner, ended: str, *, paired: bool = False, built: bool = False, app: str = UPDATED_APP) -> None:
    """The open update of ``app`` approved by ``owner`` and left as ``ended`` says,
    each step through the path a real one takes; given ``paired``, its pull
    request moves a second app (``_paired``); given ``built``, it is the
    update of an image its host builds, which pins none and which GitHub
    squashes into a commit of its own."""

    update = source_update() if built else app_update(APPS, app)
    if paired:
        update = _paired(update)
    app, image = (BUILT, "") if built else (app, update["apps"][0]["images"][0]["after"])
    merged, person = hexed("merged", APPS, app, length=40), web_principal(owner)
    failed = ended in (NOT_APPLIED, MERGED_SINCE)
    with numbered(uuid5(_STEPS, app)):
        if built:
            # The release its machine runs, which an apply before this one brought.
            automation.released_before(person, app, hexed("before", APPS, length=40))
        with frozen(timezone.now() - _MERGES - _APPLIES - _WRITES - _READ_SINCE) as clock:
            clock.step = TICK
            containers_read()
            asked = {"repository": f"example/{APPS}", "number": update["number"], "head_sha": update["head"]}
            automation.pressed(APPROVE, asked, person=person, key=f"example-approve-{app}")
            run = merge_made(merged, clock.shift) if ended != MERGING else None
            if run is not None and ended != APPLY_QUEUED:
                unit = "exit-code" if ended in (UNIT_FAILED, PARTLY) else "success"
                beside = HELD_APP if ended == PARTLY else ""
                finished = REFUSED if failed else automation.released(app, merged, image, unit=unit, failed=beside)
                site = "" if ended == MERGED_SINCE else HQ
                applied(run, None if ended in _UNDER_WAY else finished, clock.shift, site=site)
        if ended != APPLIED_UNREAD:
            containers_read()
        # GitHub's events make the read that holds the merge long before an apply ends.
        if run is not None and (built or ended != APPLYING):
            _merged_on_main(update, merged)
        if ended in (APPLIED, UNIT_FAILED) and not built:
            # Read after its apply, the container runs what the pull request pins.
            docker.recreated(app, image)
            _opened_by_last_run(update)
        if ended == BESIDE_STALE:
            _stale_pull()
        if failed:
            _stopped()
        if ended == MERGED_SINCE:
            _moved_on(merged)
        _deployment_told()
    with doors.controller("sweep"):
        close_ended()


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

    payload = {"repository": f"example/{APPS}", "app": HELD_APP}
    automation.pressed(OPEN, payload, person=web_principal(owner), key="example-open")
    if at == ASKED:
        return
    began = timezone.now()
    reading_due.take_pass(Reach(frozenset({DEPENDENCY_RUN_KIND})), began)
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
    # The pass that took the ask handed its run off, so the ask is owed no more.
    records = ProviderInventory.objects.get(kind=DEPENDENCY_RUN_KIND).records
    sweep_verdict.rows_reported({DEPENDENCY_RUN_KIND: {"ok": True, "records": records}}, began)


def checks_running() -> None:
    """The open app update's head checked again: one check passed, one
    queued when it was read, and running since, as GitHub's job event told
    HQ after the read."""

    queued = {**check_run("scan", "", timedelta(minutes=2)), "status": "queued", "started_at": None}
    running = {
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


def conflicted() -> None:
    """The open app update's branch in conflict with its base, as GitHub answers it."""

    amend(PULL_REQUEST_KIND, change={"mergeable_state": "dirty"}, number=app_update(APPS)["number"])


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
        "failures": {
            "scan": {
                "step": "Scan",
                "error": "Process completed with exit code 1.",
                "log": [],
                "annotations": annotations,
            }
        },
        "check_runs": [
            check_run("validate", "success", timedelta(hours=1), seconds=58),
            check_run("scan", "failure", timedelta(hours=1), seconds=131),
        ],
    }
    amend(PULL_REQUEST_KIND, change=failed, number=update["number"])
