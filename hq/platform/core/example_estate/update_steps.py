"""An app update's way through its steps, as each seed leaves it: its
approval queued, refused, applying or applied on its host, and the Create PR of an
app Renovate holds, from its press to the pull request its run opened."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource, ManagedResource
from hq.domains.control_plane.observations.github import (
    DEPENDENCY_RUN_KIND,
    PROVIDER,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
)
from hq.domains.control_plane.provider_adapters import INBOUND, github as delivery
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.core.audit import stamped

from . import doors
from .names import GITHUB, HQ, MACHINE, hexed, iso
from .sweep import store
from .work import APPS, HELD_APP, UPDATED_APP, app_update, check_run

# How the app update's approval ends in each seed that draws one: its preview
# waiting for the playbook worker, refused on the host, its merge made and the
# apply refused, that and a commit merged since that leaves the app alone
# (its deployment one HQ refused to ask GitHub for), still applying, applied,
# or applied by a merge that changed the machine's own half, which only a host
# run installs.
PREVIEW_QUEUED, PREVIEW_FAILED, NOT_APPLIED, APPLYING = "queued", "preview-failed", "not-applied", "applying"
APPLIED, MERGED_SINCE, HOST_CHANGED = "applied", "not-applied-merged-since", "applied-host-changed"
# The approval's steps in the order each queues the next, and how long each
# waits for its worker and then takes.
_PREVIEW, _MERGE, _APPLY = range(3)
_CLAIMED, _TOOK = timedelta(seconds=5), timedelta(seconds=40)
# What the machine says only a host run installs, and the command that runs it.
_HOST_HALF = {"host_changed": ["roles/apps_pull"], "host_run": f"ansible-playbook host.yml --limit {MACHINE}"}
# The steps a run stops on when the host refuses to start the pull.
_REFUSED = (
    ("Ask sudo whether the deploy login may start the pull unit", "ok", ""),
    ("Require sudo to let the deploy login start the pull unit", "failed", "sudo refuses to start the pull unit."),
)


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
        result={},
    )


def _moved_on(merged: str) -> None:
    """A commit merged after ``merged`` that changes none of the apps: the default branch's head moves alone."""

    repository = f"example/{APPS}"
    store(
        REPOSITORY_KIND,
        *(
            {**each, "head": {"sha": hexed("since", merged, length=40)}}
            if each.get("repository") == repository
            else each
            for each in ProviderInventory.objects.get(kind=REPOSITORY_KIND).records
        ),
    )


def _deployed(applied, merged: str, state: str, *, told: bool = False) -> None:
    """``applied``'s deployment to its machine on GitHub, as the apply asked
    for it and GitHub says it stands at ``state``: in the repository's read,
    or told by GitHub's deployment_status event since that read."""

    from hq.platform.application.work_runs import run_url

    repository, run = f"example/{APPS}", str(applied.pk)
    log = f"https://{HQ}{run_url(run)}"
    spec = {"repository": repository, "environment": MACHINE, "sha": merged, "run": run, "log_url": log}
    ManagedResource.objects.create(
        key=f"example-deployment-{APPS}-{MACHINE}", kind=delivery.DEPLOYMENT_KIND, spec={**spec, "state": state}
    )
    if told:
        status = INBOUND[PROVIDER].facts["deployment_status"]
        InboundEvent.objects.create(
            provider=PROVIDER,
            event="deployment_status.created",
            subject=repository,
            delivery_id=hexed("deployment", run, length=36),
            source=InboundSource.WORKER,
            received_at=timezone.now(),
            outcome=InboundOutcome.APPLIED,
            about=merged,
            said_at=timezone.now(),
            fact={
                **status.read(status.example)["fact"],
                "environment": MACHINE,
                "run": run,
                "state": state,
                "url": log,
            },
        )
        return
    held = {"environment": MACHINE, "sha": merged, "run": run, "state": state, "url": log, "created_at": iso()}
    store(
        REPOSITORY_KIND,
        *(
            {**each, "deployments": [{**held, "verified": [], "check_failed": False}, *each.get("deployments", [])]}
            if each.get("repository") == repository
            else each
            for each in ProviderInventory.objects.get(kind=REPOSITORY_KIND).records
        ),
    )


def _merged_on_main(update: dict, merged: str) -> None:
    """GitHub read after ``update`` merged as ``merged``: its pull request
    closed, and the default branch at that commit pinning what it moved."""

    pulls = ProviderInventory.objects.get(kind=PULL_REQUEST_KIND)
    store(PULL_REQUEST_KIND, *(each for each in pulls.records if each.get("number") != update["number"]))
    pins = [
        {"path": file["path"], "service": image["service"], "image": image["after"]}
        for file, app in zip(update["files"], update["apps"], strict=True)
        for image in app["images"]
    ]
    repository = f"example/{APPS}"
    held = ProviderInventory.objects.get(kind=REPOSITORY_KIND).records
    store(
        REPOSITORY_KIND,
        *(
            {**each, "head": {"sha": merged}, "compose_images": [*(each.get("compose_images") or ()), *pins]}
            if each.get("repository") == repository
            else each
            for each in held
        ),
    )


def _stopped() -> None:
    """The updated app's container as HQ read it after its apply failed: stopped."""

    inventory = ProviderInventory.objects.get(kind="portainer.container")
    inventory.records = [
        {**record, "state": "exited", "status": "Exited (1) 4 minutes ago"}
        if record.get("name") == UPDATED_APP
        else record
        for record in inventory.records
    ]
    inventory.save(update_fields=["records"])


def approval(owner, ended: str) -> None:
    """The open app update approved and ended as ``ended`` says, each step
    queued as its approval queues it and ended as its worker leaves it."""

    from hq.domains.control_plane.models import OperationRequest
    from hq.platform.application.app_update_approval import APPLY, applier, updates_of
    from hq.platform.application.app_update_deployments import UNNAMED
    from hq.platform.application.app_update_flow import UPDATE
    from hq.platform.application.app_updates import app_updates
    from hq.platform.application.automation_runs import CHECK, resource_key
    from hq.platform.application.controller import release_anchor
    from hq.platform.application.resource_operations import REFUSED, THEN, asked_fields, enqueue
    from hq.platform.application.security import web_principal

    update = app_update(APPS)
    repository = f"example/{APPS}"
    # The playbook the real approval previews and applies with.
    manifest = applier()
    playbook = ManagedResource.objects.get(key=resource_key(manifest.id))
    # What the real approval carries for each update the pull request makes.
    targets = [
        [each.app, target]
        for each in app_updates()
        if (each.repository, each.number) == (repository, update["number"])
        for target in each.targets
    ]
    applies = {
        "operation": manifest.id,
        "revision": manifest.revision,
        "hosts": [MACHINE],
    }
    # Each step a step of each update the pull request makes, as the real approval files them.
    filed = updates_of(repository, targets, update["head"])
    events = [
        {"host": MACHINE, "task": task, "outcome": outcome, "message": said, "warnings": [], "data": ""}
        for task, outcome, said in _REFUSED
    ]
    # The press five minutes ago, and each step after it queued a minute after the one before.
    pressed = timezone.now() - timedelta(minutes=5)
    queued = {step: pressed + timedelta(minutes=step) for step in (_PREVIEW, _MERGE, _APPLY)}

    def queue(resource, action, asked, step):
        """``asked`` queued as ``step``'s door queues it: the press is the
        person's on the web, each later step HQ's as the controller reports
        the one before it ended (``resource_operations.follow``)."""

        fields = asked_fields(web_principal(owner), reason="", **asked)
        press = step == _PREVIEW
        door = doors.page("command", name=APPLY) if press else doors.controller("report")
        stamp = {"created_at": queued[step], **({"user": owner} if press else {})}
        with stamped(lambda *_: stamp), door:
            operation, _ = enqueue(action, lambda: (resource, fields), flow=filed)
        return operation

    def record(resource, action, state, *, step, asked, result):
        operation = queue(resource, action, asked, step)
        claimed = queued[step] + _CLAIMED
        finished = {"state": state, "result": result, "claimed_at": claimed, "completed_at": claimed + _TOOK}
        OperationRequest.objects.filter(pk=operation.pk).update(
            created_at=queued[step], updated_at=claimed + _TOOK, **finished
        )
        return operation

    carried = dict(applies)
    merging = {
        "head_sha": update["head"],
        "apps": [UPDATED_APP],
        THEN: UPDATE.then(**carried, repository=repository, targets=targets),
    }
    previewed = {**applies, "parameters": {"revision": update["head"]}, CHECK: True, THEN: UPDATE.then(**merging)}
    if ended == PREVIEW_QUEUED:
        queue(playbook, "run", previewed, _PREVIEW)
        return
    if ended == PREVIEW_FAILED:
        record(
            playbook,
            "run",
            "failed",
            step=_PREVIEW,
            asked=previewed,
            result={"message": "A task failed.", "events": events},
        )
        return
    # The machine has never pulled, as a host first applied to says.
    first = {"revision": update["head"], "last_attempt": "", "ok": False}
    record(
        playbook,
        "run",
        "succeeded",
        step=_PREVIEW,
        asked=previewed,
        result={"stated": {"readings": {MACHINE: {"apps.receipt": [first]}}}},
    )
    pull = ManagedResource.objects.create(
        key=f"pull-request-{APPS}-{update['number']}",
        kind=delivery.PULL_REQUEST_KIND,
        spec={"repository": repository, "number": update["number"], "head_sha": update["head"]},
    )
    merged = hexed("merged", APPS, length=40)
    failed = ended in (NOT_APPLIED, MERGED_SINCE)
    refused = {THEN: {REFUSED: UNNAMED}} if ended == MERGED_SINCE else {}
    applied = record(
        playbook,
        "run",
        "failed" if failed else "succeeded",
        step=_APPLY,
        asked={**applies, "parameters": {"revision": merged}, THEN: UPDATE.then(repository=repository)},
        result={"message": "A task failed.", "events": events, **refused}
        if failed
        else {
            "stated": {
                "readings": {
                    MACHINE: {
                        "apps.receipt": [
                            {
                                "revision": merged,
                                "last_attempt": merged,
                                "ok": True,
                                **(_HOST_HALF if ended == HOST_CHANGED else {}),
                            }
                        ]
                    }
                }
            }
        },
    )
    if ended == APPLYING:
        _applying(applied)
    if failed:
        _merged_on_main(update, merged)
        _stopped()
    if ended == MERGED_SINCE:
        _moved_on(merged)
    # GitHub's event tells of the apply under way before any read holds it.
    if not refused:
        _deployed(
            applied,
            merged,
            "in_progress" if ended == APPLYING else "failure" if failed else "success",
            told=ended == APPLYING,
        )
    merge = record(
        pull,
        "merge",
        "succeeded",
        step=_MERGE,
        asked=merging,
        result={"status": {"merge_sha": merged}, THEN: {"run": str(applied.pk)}},
    )
    # Ended as the controller's report ends it.
    with doors.controller("report"):
        release_anchor(merge)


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
    opened = {
        "repository": f"example/{APPS}",
        "branch": f"renovate/{HELD_APP}",
        "result": "pr-created",
        "pull_request": 61,
        "files": [f"compose/{HELD_APP}/compose.yaml"],
    }
    store(
        DEPENDENCY_RUN_KIND,
        {
            "connection_ref": GITHUB,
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

    held = ProviderInventory.objects.get(kind=PULL_REQUEST_KIND).records
    queued = {**check_run("scan", "", timedelta(minutes=2)), "status": "queued", "started_at": None}
    running = {
        "checks": {"state": "pending", "total": 2, "failing": [], "running": 1, "names": ["validate", "scan"]},
        "check_runs": [check_run("validate", "success", timedelta(minutes=3), seconds=58), queued],
    }
    store(PULL_REQUEST_KIND, *({**each, **running} if each.get("number") == 58 else each for each in held))
    update = next(each for each in held if each.get("number") == 58)
    job = INBOUND[PROVIDER].facts["workflow_job"]
    said = job.read(job.example)
    started = iso(timedelta(minutes=1))
    InboundEvent.objects.create(
        provider=PROVIDER,
        event="workflow_job.in_progress",
        subject=str(update["repository"]),
        delivery_id=hexed("scan", length=36),
        source=InboundSource.WORKER,
        received_at=timezone.now(),
        outcome=InboundOutcome.APPLIED,
        about=str(update["head"]),
        said_at=timezone.now(),
        fact={**said["fact"], "name": "scan", "started_at": started, "url": queued["url"]},
    )
