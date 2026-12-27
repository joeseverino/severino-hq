"""What the walk of every workflow draws from: the heads and checks GitHub
reads, what a worker's report says of a run, and the orders each walk opens on."""

from datetime import datetime, timedelta

from hq.domains.control_plane.models import OperationRequest

from ..github_estate_testing import check_runs
from .procedures import BACK, HOST_APPLY, MACHINE, READY
from .test_app_update_approval import APPLY, receipt

HEAD, MOVED, MERGED = "f" * 40, "e" * 40, "c" * 40
CHECKS = {
    "passing": check_runs(scan="success"),
    "running": check_runs(scan=""),
    "failing": check_runs(scan="failure"),
}
# The heads of the playbooks' branch HQ reads, each changing the file the previewed playbook runs.
HEADS = ("a" * 40, "b" * 40)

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
    """What a play states it changed on the machine, or would in check mode."""

    return {
        "readings": {
            MACHINE: {"host.recap": [{"host": MACHINE, "ok": 9, "changed": changed, "unreachable": 0, "failed": 0}]}
        }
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


# Where an example opens: events of the walk's own, each with what it is given, in
# an order the walk alone seldom takes, so each promise is asked where it could break.
OPENINGS = {
    "nothing asked": (),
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
    "an approved apply of a head reported long after HQ gave it up": (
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
