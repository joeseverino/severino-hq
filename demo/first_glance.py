"""The example estate settled for a first-time visitor, as the demo's healthy
first glance promises; what it does and why is in ``demo/README.md``."""

from collections import Counter
from datetime import timedelta
from typing import Literal

from django.db.models import F
from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.assets.services import serialize_asset
from hq.domains.assets.specs import UNPRICED
from hq.domains.control_plane import inbound_worker
from hq.domains.control_plane.models import ApprovalRequest, InboundSource, OperationRequest, OperationState
from hq.domains.control_plane.observations.cloudflare import EDGE_CERTIFICATE_KIND, WORKER_KIND
from hq.domains.control_plane.observations.github import (
    REPOSITORY_KIND,
    WEBHOOK_KIND,
    WORKFLOW_RUN_KIND,
)
from hq.domains.control_plane.observations.host import (
    EDGE_REBOOT_KIND,
    FILESYSTEM_KIND,
    HEALTH_KIND,
    REBOOT_KIND,
    UNIT_KIND,
    HostHealthRecord,
)
from hq.domains.control_plane.observations.npm import CERTIFICATE_KIND as PROXY_CERTIFICATE_KIND
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.expenses.models import Expense
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.domains.receipts.models import Receipt
from hq.domains.receipts.services import UPDATE as RECEIPT_UPDATE, serialize_receipt
from hq.platform.application import readings
from hq.platform.application.action_items import item_key
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE
from hq.platform.application.approvals import REJECT, offers
from hq.platform.application.attention import APPROVALS, INFRASTRUCTURE
from hq.platform.application.capabilities import run_capability
from hq.platform.application.change_flow import CHANGE
from hq.platform.application.controller import claim_next_operation
from hq.platform.application.dashboard import estate_rows, readable_queue
from hq.platform.application.facts import records_of
from hq.platform.application.findings.derived import raised_findings
from hq.platform.application.findings.model import matter_key
from hq.platform.application.github_estate import SERIOUS_ALERTS
from hq.platform.application.inbound_events import channel
from hq.platform.application.instance_rows import close_ended
from hq.platform.application.instances import OUTCOME_SHOWN
from hq.platform.application.inventory import keep_stated
from hq.platform.application.projection import projection_scope
from hq.platform.application.read_requests import forced_reads
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.report_testing import bridged
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.core.example_estate import (
    LEFT_ON_PURPOSE,
    automation,
    docker,
    doors,
    fix_steps,
    infra,
    network,
    rehearsals,
    update_steps,
    work,
)
from hq.platform.core.example_estate.agents import ASSISTANT, DEPLOYER
from hq.platform.core.example_estate.names import EDGE, HQ, MACHINE, SERVICES, iso, stamp
from hq.platform.core.example_estate.sweep import CONTROLLER as CONTROLLER_ID
from hq.platform.core.models import AgentDevice

# The sets that are the example estate; the empty one has nothing to settle.
ESTATES = ("showcase", "standard")
# The agent's request kept waiting for a person: its change to a DNS rewrite.
_KEPT_REQUEST = "infrastructure.resource.update"
# What is left to do on purpose, as the estate declares it beside its records.
_KEPT = tuple(item_key(INFRASTRUCTURE, matter_key(*finding)) for finding in LEFT_ON_PURPOSE)


def settle(owner) -> list[str]:
    """The estate as its owner keeps it, and the keys of what is left to do on purpose."""

    person = web_principal(owner)
    _decide_held(person)
    _approve_server(person)
    # A later scan read the commit adopted, so no scan stands failed or unadoptable.
    automation.rescanned()
    _finish_waiting()
    _run_again_what_did_not_finish(person)
    _update_applied(owner, person)
    _ran_to_the_end()
    _ended_a_while_ago()
    _swept_since()
    infra.token_renewed()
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


def _approve_server(person) -> None:
    """The server, a tagged device, approved for each agent that waits on it."""

    for client in (ASSISTANT, DEPLOYER):
        device = AgentDevice.objects.get(identity__client_id=client, name=MACHINE)
        with doors.page("agent_device_approval"):
            answer = run_capability(
                APPROVE_AGENT_DEVICE,
                {"approved": True},
                principal=person,
                target=str(device.pk),
                idempotency_key=f"demo-approve-server-{device.pk}",
            ).answer
        _refused(answer)


def _refused(answer: dict) -> None:
    """A refusal stops the build: a demo settled halfway would break its promise in silence."""

    if not answer.get("ok"):
        raise RuntimeError(f"The demo's settling was refused: {answer}")


def _finish_waiting() -> None:
    """The worker finishes the run it holds, then takes each run that waits
    for it and finishes it; a claim also ends a run whose worker stopped
    reporting."""

    held = OperationRequest.objects.filter(state=OperationState.CLAIMED, claimed_by=automation.WORKER)
    for run in held:
        automation.finished(run)
    while True:
        with doors.controller("claim"):
            claimed = claim_next_operation(automation.WORKER, capabilities=automation.CLAIMS_RUNS)["operation"]
        if claimed is None:
            return
        automation.finished(OperationRequest.objects.get(pk=claimed["id"]))


def _update_applied(owner, person) -> None:
    """The playbook that applies app updates adopted, and the open app update
    approved and applied by it, its deployment live on GitHub, each other
    app's release out applied, and the thumbnailer's Fix merged and applied."""

    automation.applies_updates(person, (MACHINE,))
    update_steps.approval(owner, update_steps.APPLIED)
    docker.applied_out()
    # Carried to its apply, the fix HQ proposes is told by its pull request
    # and run, and the dashboard opens with the agent's DNS change alone.
    fix_steps.fixing(owner, fix_steps.APPLIED)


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
        for host in newest.input["hosts"]:
            automation.ran_again(manifest, host, person)


def _ended_a_while_ago() -> None:
    """The work the settling pressed, dated past the time its outcome stays
    on Needs you: a static copy never moves on, so the outcome would stay."""

    ago = OUTCOME_SHOWN + timedelta(minutes=5)
    ended = OperationRequest.objects.filter(completed_at__isnull=False, instance__isnull=False).values("pk")
    OperationRequest.objects.filter(pk__in=ended).update(
        created_at=F("created_at") - ago, claimed_at=F("claimed_at") - ago, completed_at=F("completed_at") - ago
    )
    decided = ApprovalRequest.objects.filter(decided_at__isnull=False, instance__isnull=False)
    decided.update(created_at=F("created_at") - ago, decided_at=F("decided_at") - ago)
    # What is over ends, as HQ's next pass ends it, before it is dated.
    close_ended()
    automation.date_instances()


def _ran_to_the_end() -> None:
    """Each of HQ's own jobs under way or waiting its turn, run to its end:
    a static copy never moves on, so a page would show it running forever."""

    for job in Job.objects.filter(state__in=work.LIVE):
        job.delete()
        runner.run(job.kind, job.label, lambda _progress: {}, actor=job.actor, request=job.request)


def _swept_since() -> None:
    """The controller's next sweep, after the machine restarted for its
    updates, a build's leftovers were cleared from its root, the service
    systemd kept restarting was fixed, which leaves it off the reading, the
    edge's failed update job started again, each device updated to the
    Tailscale release out and each whose tailnet key runs out signed in
    again, the certificates
    Nginx Proxy Manager held for no name were deleted, Cloudflare's edge
    certificates renewed, the events Worker was
    deployed again with Tailscale's secret, and the App's webhook secret set
    to the one the Worker checks."""

    now = stamp()
    renewed = iso(-timedelta(days=network.SETTINGS["devicesKeyDurationDays"]))
    restarted = {"pending": False, "since": "", "packages": [], "scheduled_action": "", "scheduled_at": ""}
    healthy = {
        REBOOT_KIND: lambda record: {**record, **restarted},
        EDGE_REBOOT_KIND: lambda record: {**record, **restarted},
        FILESYSTEM_KIND: lambda record: {**record, "free_bytes": max(record["free_bytes"], record["total_bytes"] // 2)},
        UNIT_KIND: lambda record: None if record.get("foreign") else record,
        TAILNET_KIND: lambda record: (
            {**record, "update_available": False} | ({"key_expires": renewed} if record.get("key_expires") else {})
        ),
        PROXY_CERTIFICATE_KIND: lambda record: record if record["serves"] else None,
        EDGE_CERTIFICATE_KIND: lambda record: {**record, "expires_on": iso(-timedelta(days=90))},
        WORKER_KIND: _deployed_worker,
        WEBHOOK_KIND: lambda record: {
            **record,
            "deliveries": [{**each, **_DELIVERED} for each in record["deliveries"]],
        },
        REPOSITORY_KIND: _repository,
        WORKFLOW_RUN_KIND: _run_passed,
    }
    payload = {}
    for kind, settled in healthy.items():
        records = [record.stored() for held in ProviderInventory.objects.filter(kind=kind) for record in held.loaded]
        kept = (settled(record) for record in records)
        payload[kind] = {"ok": True, "records": [{**record, "read_at": now} for record in kept if record]}
    bridged(READINGS_ACTION, payload, controller_id=CONTROLLER_ID)
    # The deploy approved above runs: HQ's container is recreated on its image.
    (container,) = (each for name, each, _port, _image in SERVICES if name == HQ)
    docker.recreated(container, rehearsals.APPROVED.image)
    # The host health playbook's next run on the edge, after its agent's
    # update job was started again and ran.
    (edge,) = (record for record in records_of(HostHealthRecord) if record.machine == EDGE)
    ran = {**edge.stored(), "units_failed": [], "journal_errors": 0, "journal_errors_by_unit": {}}
    keep_stated({EDGE: {HEALTH_KIND: [ran]}}, read_at=timezone.now())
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
        held.kind: {"ok": True, "records": [{**record.stored(), "read_at": now} for record in held.loaded]}
        for held in ProviderInventory.objects.filter(kind__in=forced)
    }
    if payload:
        bridged(READINGS_ACTION, payload, controller_id=CONTROLLER_ID)


# How GitHub's delivery log says an answered delivery.
_DELIVERED = {"status": "OK", "status_code": 200, "delivered_at": iso(timedelta(minutes=2))}


def _deployed_worker(record: dict) -> dict:
    """The events Worker deployed from the commit production runs, which
    holds the secret Tailscale signs with, so its deliveries are accepted."""

    if record["name"] != inbound_worker.SETTINGS["name"]:
        return record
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
    deploy that waited on its reviewer approved and live, the serious alert
    a release fixes gone with the update to it, and the alert no release
    fixes dismissed as a risk the owner takes."""

    if record["checks"].get("state") == "failure":
        record = {**record, "checks": {**record["checks"], "state": "success", "failing": [], "failures": {}}}
    if record.get("waiting"):
        record = work.unheld(record)
        record = {**record, "deployments": [work.approved(), *map(_replaced, record["deployments"])]}
    if alerts := record.get("dependabot_alerts"):
        kept = [
            alert for alert in alerts if alert.get("first_patched_version") and alert["severity"] not in SERIOUS_ALERTS
        ]
        counts = Counter(alert["severity"] for alert in kept)
        record = {**record, "dependabot_alerts": kept, "alerts": {**record["alerts"], "dependabot": dict(counts)}}
    return record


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
        fields: tuple[Literal["vendor", "date", "amount", "notes", "related_asset"], ...] = (
            "vendor",
            "date",
            "amount",
            "notes",
            "related_asset",
        )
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
    kept = [
        *_KEPT,
        *(item_key(APPROVALS, matter_key(CHANGE.name, str(pk))) for pk in held.values_list("pk", flat=True)),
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
        found = estate_rows(raised_findings(principal=cli_principal()), cli_principal())
        return sorted({item["key"] for item in (*found, *readable_queue(web_principal(owner)))})
