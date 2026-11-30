"""The example estate settled for a first-time visitor, as the demo's healthy
first glance promises; what it does and why is in ``demo/README.md``."""

from collections import Counter
from datetime import timedelta

from hq.domains.assets.models import Asset
from hq.domains.assets.services import serialize_asset
from hq.domains.assets.specs import UNPRICED
from hq.domains.control_plane import inbound_worker
from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.models import (
    ApprovalRequest,
    InboundSource,
    OperationRequest,
    OperationState,
    ProviderInventory,
)
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
from hq.domains.control_plane.observations.github import (
    INSTALLATION_KIND,
    REPOSITORY_KIND,
    WEBHOOK_KIND,
    WORKFLOW_RUN_KIND,
)
from hq.domains.control_plane.observations.host import EDGE_REBOOT_KIND, FILESYSTEM_KIND, REBOOT_KIND, UNIT_KIND
from hq.domains.control_plane.observations.npm import CERTIFICATE_KIND as PROXY_CERTIFICATE_KIND
from hq.domains.control_plane.provider_adapters.github import granting
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.expenses.models import Expense
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.domains.receipts.models import Receipt
from hq.domains.receipts.services import UPDATE as RECEIPT_UPDATE, serialize_receipt
from hq.platform.application import certificate_renewal, readings
from hq.platform.application.action_items import item_key
from hq.platform.application.agent_devices import device_anchor
from hq.platform.application.approvals import REJECT, offers
from hq.platform.application.attention import APPROVAL, APPROVALS, INFRASTRUCTURE
from hq.platform.application.automation_runs import capability_name, command_type, request_run
from hq.platform.application.capabilities import run_capability
from hq.platform.application.containers.findings import UNPINNED, UPDATE as IMAGE_UPDATE
from hq.platform.application.controller import ControllerReport, claim_next_operation, renew_operation, report_operation
from hq.platform.application.dashboard import estate_rows, readable_queue
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.model import matter_key
from hq.platform.application.github_findings import configured
from hq.platform.application.inbound_events import channel
from hq.platform.application.integration_specs import IDEMPOTENCY_FIELD
from hq.platform.application.projection import projection_scope
from hq.platform.application.read_requests import forced_reads
from hq.platform.application.references import Kind
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.report_testing import bridged
from hq.platform.application.run_outcome import Ending, ended_as
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.core.example_estate import automation, doors, network, work
from hq.platform.core.example_estate.agents import ASSISTANT
from hq.platform.core.example_estate.docker import BY_TAG
from hq.platform.core.example_estate.infra import CERTIFICATE
from hq.platform.core.example_estate.names import LAPTOP_NAME, MACHINE, NEWER, iso, stamp
from hq.platform.core.example_estate.sweep import CONTROLLER as CONTROLLER_ID
from hq.platform.core.models import AgentDevice

# The sets that are the example estate; the empty one has nothing to settle.
ESTATES = ("showcase", "standard")
# The agent's request kept waiting for a person, its change to a DNS rewrite,
# beside the owner's laptop it called from, which they have not approved.
_KEPT_REQUEST = "infrastructure.resource.update"
# What is left to do on purpose, each by the key its finding's rule gives it:
# the images with an update, which fold under one name, the image run by tag
# alone, and the certificate whose renewal has not run.
_KEPT = (
    *(item_key(INFRASTRUCTURE, matter_key(IMAGE_UPDATE, Kind.MACHINE.of(MACHINE), name)) for name in sorted(NEWER)),
    item_key(INFRASTRUCTURE, matter_key(UNPINNED, Kind.MACHINE.of(MACHINE), BY_TAG)),
    item_key(INFRASTRUCTURE, matter_key(certificate_renewal.DUE.rule, Kind.CERTIFICATE.of(CERTIFICATE), CERTIFICATE)),
)


def settle(owner) -> list[str]:
    """The estate as its owner keeps it, and the keys of what is left to do on purpose."""

    person = web_principal(owner)
    _decide_held(person)
    # A later scan read the commit adopted, so no scan stands failed or unadoptable.
    automation.rescanned()
    _finish_waiting()
    _run_again_what_did_not_finish(person)
    _ran_to_the_end()
    _swept_since()
    _file_dropped_receipts(person)
    _cost_handed_down(person)
    _read_what_was_asked()
    return _left_on_purpose(person)


def _decide_held(person) -> None:
    for held in ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING).exclude(capability=_KEPT_REQUEST):
        (reject,) = (link for link in offers(person, [held])[held.pk].actions if link.name == REJECT)
        with doors.request(reject.url):
            answer = run_capability(
                REJECT,
                {"approval_id": str(held.id), "note": "Not now."},
                principal=person,
                idempotency_key=f"demo-reject-{held.id}",
            ).answer
        _refused(answer)


def _refused(answer: dict) -> None:
    """A refusal stops the build: a demo settled halfway would break its promise in silence."""

    if not answer.get("ok"):
        raise RuntimeError(f"The demo's settling was refused: {answer}")


def _report(operation_id: str) -> None:
    """The worker's report that the run did what it was asked on each machine."""

    run = OperationRequest.objects.get(pk=operation_id)
    # A run's tasks reach its record through the worker's renewal, as a real worker's do.
    with doors.controller("renew"):
        renew_operation(
            operation_id,
            controller_id=automation.WORKER,
            events=[
                {"host": host, "task": "Run the playbook", "outcome": "ok", "message": "", "warnings": [], "data": ""}
                for host in run.input["hosts"]
            ],
        )
    report = ControllerReport(
        success=True, observed_generation=run.input["generation"], outcome=ended_as(Ending.SUCCEEDED)
    )
    with doors.controller("report"):
        report_operation(operation_id, report, controller_id=automation.WORKER)


def _finish_waiting() -> None:
    """The worker finishes the run it holds, then takes each run that waits
    for it and finishes it; a claim also ends a run whose worker stopped
    reporting."""

    held = OperationRequest.objects.filter(state=OperationState.CLAIMED, claimed_by=automation.WORKER)
    for operation_id in held.values_list("pk", flat=True):
        _report(str(operation_id))
    while True:
        with doors.controller("claim"):
            claimed = claim_next_operation(automation.WORKER, capabilities=automation.CLAIMS_RUNS)["operation"]
        if claimed is None:
            return
        _report(claimed["id"])


def _run_again_what_did_not_finish(person) -> None:
    """Each playbook whose newest run ended without finishing, run again on the
    same machines, and finished."""

    ended = (OperationRequest.State.FAILED, OperationRequest.State.CANCELLED)
    for manifest in automation.procedures():
        newest = (
            OperationRequest.objects.filter(action=OperationRequest.Action.RUN, input__operation=manifest.id)
            .order_by("-created_at")
            .first()
        )
        if newest is None or newest.state not in ended:
            continue
        key = f"demo-run-again-{manifest.id}"
        command = command_type(manifest).model_validate(
            {"hosts": newest.input["hosts"], **({IDEMPOTENCY_FIELD: key} if manifest.effect != "read" else {})}
        )
        with doors.request(f"/commands/{capability_name(manifest.id)}/"):
            request_run(manifest, command, principal=person, idempotency_key=key)
    _finish_waiting()


def _ran_to_the_end() -> None:
    """Each of HQ's own jobs under way or waiting its turn, run to its end:
    a static copy never moves on, so a page would show it running forever."""

    for job in Job.objects.filter(state__in=work.LIVE):
        job.delete()
        runner.run(job.kind, job.label, lambda _progress: {}, actor=job.actor, request=job.request)


def _swept_since() -> None:
    """The controller's next sweep, after the machine restarted for its
    updates, a build's leftovers were cleared from its root, the service
    systemd kept restarting was fixed, which leaves it off the reading, each
    device whose tailnet key runs out was signed in again, the certificates
    Nginx Proxy Manager held for no name were deleted, the events Worker was
    deployed again with Tailscale's secret, the App's webhook secret set
    to the one the Worker checks, and its installation given every repository
    HQ acts on and every permission it is registered with."""

    now = stamp()
    renewed = iso(-timedelta(days=network.SETTINGS["devicesKeyDurationDays"]))
    restarted = {"pending": False, "since": "", "packages": [], "scheduled_action": "", "scheduled_at": ""}
    healthy = {
        REBOOT_KIND: lambda record: {**record, **restarted},
        EDGE_REBOOT_KIND: lambda record: {**record, **restarted},
        FILESYSTEM_KIND: lambda record: {**record, "free_bytes": max(record["free_bytes"], record["total_bytes"] // 2)},
        UNIT_KIND: lambda record: None if record.get("foreign") else record,
        TAILNET_KIND: lambda record: {**record, "key_expires": renewed} if record.get("key_expires") else record,
        PROXY_CERTIFICATE_KIND: lambda record: record if record["serves"] else None,
        WORKER_KIND: _deployed_worker,
        WEBHOOK_KIND: lambda record: {**record, "failing": 0, "newest": {**record["newest"], **_DELIVERED}},
        INSTALLATION_KIND: _installed,
        REPOSITORY_KIND: _repository,
        WORKFLOW_RUN_KIND: _run_passed,
    }
    payload = {}
    for kind, settled in healthy.items():
        records = ProviderInventory.objects.filter(kind=kind).values_list("records", flat=True).first() or []
        kept = (settled(record) for record in records)
        payload[kind] = {"ok": True, "records": [{**record, "read_at": now} for record in kept if record]}
    with doors.controller(READINGS_ACTION):
        bridged(READINGS_ACTION, payload, controller_id=CONTROLLER_ID)
    # The host's event reader, running again, says it is listening.
    readings.record(readings.heartbeat(channel(InboundSource.HOST)), {})


def _read_what_was_asked() -> None:
    """The controller's read of what each read still asked for forces (the
    host's event reader, heard again, asks for what it may have missed), each
    reading as HQ holds it: a static copy never moves on, so a page would
    show that read under way forever."""

    forced = {kind for read in forced_reads() for kind in read.kinds or ()}
    now = stamp()
    payload = {
        kind: {"ok": True, "records": [{**record, "read_at": now} for record in records]}
        for kind, records in ProviderInventory.objects.filter(kind__in=forced).values_list("kind", "records")
    }
    if payload:
        with doors.controller(READINGS_ACTION):
            bridged(READINGS_ACTION, payload, controller_id=CONTROLLER_ID)


def _installed(record: dict) -> dict:
    """The App's installation covering every repository HQ acts on and
    granting every permission HQ asks of it."""

    every = {*record["repositories"], *(name for name, _by in configured().values())}
    return {
        **record,
        "repositories": sorted(every),
        "permissions": {**record["permissions"], **granting(credential_permissions("github_app"))},
    }


# How GitHub's delivery log says an answered delivery.
_DELIVERED = {"status": "OK", "status_code": 200, "delivered_at": iso(timedelta(minutes=2))}


def _deployed_worker(record: dict) -> dict:
    """The events Worker deployed from the commit production runs, which
    holds the secret Tailscale signs with, so its deliveries are accepted;
    the site taken off workers.dev."""

    if record["name"] != inbound_worker.SETTINGS["name"]:
        return {**record, "subdomain": ""}
    answers = [{**answer, "status": 202} if answer["route"] == "/tailscale" else answer for answer in record["answers"]]
    latest = record["deployments"][0]
    versions = [{**version, "tag": inbound_worker.deploy_tag()} for version in latest["versions"]]
    deployed = {
        **latest,
        "id": "example-deployment-current",
        "created_on": iso(timedelta(hours=1)),
        "versions": versions,
    }
    return {**record, "deployments": [deployed, *record["deployments"]], "answers": answers}


def _repository(record: dict) -> dict:
    """Each repository as GitHub reads it next: the failing branch fixed, the
    deploy that waited on its reviewer approved and live, and the alert no
    release fixes dismissed as a risk the owner takes."""

    if record["checks"].get("state") == "failure":
        record = {**record, "checks": {**record["checks"], "state": "success", "failing": [], "failures": {}}}
    if waiting := record.get("waiting"):
        (reviewer,) = record["environments"][0]["reviewers"]
        live = [_went_live(run, reviewer) for run in waiting]
        record = {**record, "waiting": [], "deployments": [*live, *map(_replaced, record["deployments"])]}
    if alerts := record.get("dependabot_alerts"):
        fixable = [alert for alert in alerts if alert.get("first_patched_version")]
        counts = Counter(alert["severity"] for alert in fixable)
        record = {**record, "dependabot_alerts": fixable, "alerts": {**record["alerts"], "dependabot": dict(counts)}}
    return record


def _went_live(run: dict, reviewer: str) -> dict:
    """A deploy run that waited on ``reviewer``, approved and live with every check passing."""

    return {
        "environment": run["environments"][0],
        "sha": run["sha"],
        "state": "success",
        "outcome": "live",
        "check_failed": False,
        "created_at": run["created_at"],
        "ended_at": iso(timedelta(minutes=10)),
        "url": run["url"],
        "approved_by": reviewer,
        "verified": [{"name": "Verify the image signature", "conclusion": "success"}],
    }


def _replaced(deployment: dict) -> dict:
    return {**deployment, "state": "inactive"} if deployment["state"] == "success" else deployment


def _run_passed(run: dict) -> dict:
    """A workflow's newest run on a default branch, run again and passed."""

    return (
        {**run, "conclusion": "success"} if run.get("branch") == "main" and run.get("conclusion") == "failure" else run
    )


def _file_dropped_receipts(person) -> None:
    """Each receipt dropped in and not yet filed, linked to the expense of its
    amount and vendor without a receipt, as its match page links one."""

    for receipt in Receipt.objects.filter(related_expense__isnull=True, related_asset__isnull=True):
        expense = Expense.objects.filter(
            total_cost=receipt.amount, vendor=receipt.vendor, receipts__isnull=True
        ).first()
        if expense is None:
            continue
        details = serialize_receipt(receipt)
        fields = ("vendor", "date", "amount", "notes", "related_asset")
        with doors.page("receipts:match", pk=receipt.pk):
            answer = run_capability(
                RECEIPT_UPDATE,
                {field: details[field] for field in fields} | {"related_expense": expense.pk},
                principal=person,
                target=receipt.pk,
                idempotency_key=f"demo-file-receipt-{receipt.pk}",
            ).answer
        _refused(answer)


def _cost_handed_down(person) -> None:
    """Each asset with no cost written, handed down, written as costing nothing."""

    fields = ("item_name", "slug", "vendor", "category", "purchase_date", "business_use_percentage", "status")
    for asset in Asset.objects.filter(UNPRICED.keeps):
        details = serialize_asset(asset)
        with doors.page("assets:edit", slug=asset.slug):
            answer = run_capability(
                "asset.update",
                {field: details[field] for field in fields} | {"total_cost": "0.00"},
                principal=person,
                target=asset.slug,
                idempotency_key=f"demo-cost-{asset.slug}",
            ).answer
        _refused(answer)


def _left_on_purpose(person) -> list[str]:
    """What the queue holds once settled, which is what is left on purpose
    and nothing else: a build whose settling left another item, or found one
    kept on purpose gone, stops, since a page would then show it live."""

    held = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING, capability=_KEPT_REQUEST)
    device = AgentDevice.objects.get(identity__client_id=ASSISTANT, name=LAPTOP_NAME)
    kept = [
        *_KEPT,
        *(item_key(APPROVALS, matter_key(APPROVAL, str(pk))) for pk in held.values_list("pk", flat=True)),
        item_key(APPROVALS, matter_key(APPROVAL, device_anchor(device.pk))),
    ]
    with projection_scope():
        keys = [item["key"] for item in readable_queue(person)]
    if unsettled := sorted(set(keys) ^ set(kept)):
        raise RuntimeError(f"The demo's queue differs from what it leaves on purpose: {unsettled}")
    return keys


def raised(owner) -> list[str]:
    """The key of everything the estate raises, as any page draws it: each
    finding of its rules, those the queue leaves out included, and each item
    on its owner's queue. A page drawing one of these that is not left on
    purpose tells a story Needs you does not."""

    with projection_scope():
        found = estate_rows(estate_findings(principal=cli_principal()))
        return sorted({item["key"] for item in (*found, *readable_queue(web_principal(owner)))})
