"""The example estate as the demo shows it: three changes carried from their
press to their machine, and what is left to do; ``demo/README.md`` says why."""

from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.app_releases import PULLED
from hq.platform.application.cadence import note_automation
from hq.platform.application.change_flow import CHANGE
from hq.platform.application.dashboard import estate_rows, readable_notifications
from hq.platform.application.derivation_testing import TICK, frozen
from hq.platform.application.findings.derived import raised_findings
from hq.platform.application.findings.model import matter_key
from hq.platform.application.instance_rows import close_ended
from hq.platform.application.notification_sources import APPROVALS
from hq.platform.application.notifications import item_key
from hq.platform.application.projection import projection_scope
from hq.platform.application.refused_reports import READINGS_ACTION
from hq.platform.application.report_testing import bridged
from hq.platform.application.security import cli_principal, web_principal
from hq.platform.core.example_estate import agents, automation, docker, fix_steps, history, update_steps, work
from hq.platform.core.example_estate.names import MACHINE, stamp
from hq.platform.core.example_estate.network import SITE_WORKER
from hq.platform.core.example_estate.sweep import CONTROLLER as CONTROLLER_ID, amend, read_again

# The sets that are the example estate at rest; the empty one has nothing to settle.
ESTATES = ("showcase",)
# How long ago the update was approved, long enough that no page still shows
# its outcome, how long until the next was, and how long after them Fix was pressed.
_PRESSED, _BETWEEN, _THEN = timedelta(days=3, hours=2, minutes=11), timedelta(minutes=9), timedelta(hours=19)


def settle(owner) -> list[str]:
    """The estate with its three changes told, and the keys of what is left to do on purpose."""

    _changes_applied(owner)
    # The site answers at its own domain alone.
    amend(WORKER_KIND, change={"on_workers_dev": False, "previews": False}, name=SITE_WORKER)
    # What the sweep adopts, HQ has held since the machine's first months.
    with history.dated(owner):
        _swept()
    # The adopted playbook's command joined HQ's API, which the controller applied.
    agents.pocket_id_manager("registered")
    return _left_on_purpose(web_principal(owner))


def _changes_applied(owner) -> None:
    """The playbook that applies app updates adopted, two app updates approved
    and applied by it, one after the other, each deployment live on GitHub,
    and the thumbnailer's Fix merged and applied the day after."""

    with frozen(timezone.now() - _PRESSED) as clock:
        # Each act after the one before it, as the pages list them.
        clock.step = TICK
        # Read as it stands then: a reading dated after an act would say what became of it.
        read_again()
        docker.privileged()
        automation.applies_updates(web_principal(owner), (MACHINE,))
        for app in (work.HELD_APP, work.UPDATED_APP):
            update_steps.opened(app)
            update_steps.approval(owner, update_steps.APPLIED, app=app)
            # HQ's next pass reads the container healthy and ends the update.
            read_again()
            close_ended()
            clock.shift(_BETWEEN)
        clock.shift(_THEN)
        _workers_arrive()
        fix_steps.fixing(owner, fix_steps.APPLIED, passes=clock.shift)
        # What is over ends, as HQ's next pass ends it, before it is dated.
        close_ended()
    # Each container last started when a run last changed it.
    for run in OperationRequest.objects.filter(input__operation=automation.APPS_APPLY).order_by("completed_at"):
        for readings in run.result["stated"]["readings"].values():
            for release in readings[PULLED]:
                if release["changed"]:
                    docker.started(release["service"], run.completed_at)
    _workers_arrive()


def _workers_arrive() -> None:
    for profile in automation.PROFILES:
        note_automation(profile)


def _swept() -> None:
    """The controller's last sweep, each reading as HQ holds it: what it reads
    is adopted, and each read asked for is answered, which a static copy
    would show under way forever."""

    now = stamp()
    payload = {
        held.kind: {
            "ok": True,
            "records": [{**record.stored(), "read_at": now} for record in held.loaded],
            "refused_parts": held.refused_parts,
        }
        for held in ProviderInventory.objects.all()
    }
    bridged(READINGS_ACTION, payload, controller_id=CONTROLLER_ID)
    # And what the registries publish of the images it found.
    work.looked_up()


def _left_on_purpose(person) -> list[str]:
    """What Notifications holds, which is what is left on purpose and nothing
    else: a build whose notifications hold another item, or lacks one kept on
    purpose, stops, since a page would then show it live."""

    held = ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING)
    kept = [item_key(APPROVALS, matter_key(CHANGE.name, str(pk))) for pk in held.values_list("pk", flat=True)]
    with projection_scope():
        keys = [item["key"] for item in readable_notifications(person)]
    if unsettled := sorted(set(keys) ^ set(kept)):
        raise RuntimeError(f"The demo's notifications differ from what it leaves on purpose: {unsettled}")
    return keys


def raised(owner) -> list[str]:
    """The key of everything the estate raises, as any page draws it: each
    finding of its rules, those Notifications leaves out included, and each item
    in its owner's notifications. A page drawing one of these that is not left on
    purpose tells a story Notifications does not."""

    with projection_scope():
        found = estate_rows(raised_findings(principal=cli_principal()), cli_principal())
        return sorted({item["key"] for item in (*found, *readable_notifications(web_principal(owner)))})
