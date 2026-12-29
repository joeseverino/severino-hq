"""The estate's automation: the example procedures adopted and weeks of runs
(``runs``), and, for a set that draws them, a run ending each way, one working
and one waiting (``unsettled``).

Each is carried out through the paths a real one takes. The repository is
synthetic, three ``homelab.*`` procedures with a default for every input, so a
seed can ask for a run knowing only its id.
"""

import hashlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import count
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models import F, QuerySet, UUIDField
from django.utils import timezone
from pydantic import MISSING, TypeAdapter

from hq.domains.control_plane.models import (
    ApprovalRequest,
    CapabilityRule,
    ManagedResource,
    OperationHost,
    OperationLease,
    OperationRequest,
    WorkflowEnd,
    WorkflowInstance,
)
from hq.domains.control_plane.observations.automation import AutomationLoginRecord
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.observations.host import HEALTH_KIND
from hq.domains.control_plane.observations.portainer import STACK_KIND
from hq.domains.control_plane.playbook_models import AdoptedCatalog, SourceProposal
from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND, SOURCE_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.jobs.models import Job
from hq.platform.application import automation_logins
from hq.platform.application.agent_registry import observe
from hq.platform.application.app_update_approval import APPLY as APPLY_UPDATE, APPROVE as APPROVE_UPDATE
from hq.platform.application.approvals import APPROVE, is_held
from hq.platform.application.automation_adoption import ADOPT, catch_up, judged, operation_registry
from hq.platform.application.automation_catalog import SourceCatalog
from hq.platform.application.automation_procedures import AdoptedProcedure
from hq.platform.application.automation_runs import (
    APPLY as APPLY_PREVIEW,
    REJECT as REJECT_PREVIEW,
    applies_all,
    asks_nothing,
    capability_name,
    resource_key,
    run_profile,
)
from hq.platform.application.automation_sources import SCAN, queue_scan
from hq.platform.application.cadence import AUTOMATION_WORK, automation_heartbeat, note_automation
from hq.platform.application.capabilities import run_capability
from hq.platform.application.controller import ControllerReport, claim_next_operation, renew_operation, report_operation
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.instance_rows import close_ended, rows, work_ended
from hq.platform.application.machines import machine_catalog
from hq.platform.application.outbound_work import run_for_host
from hq.platform.application.projection import projection_scope
from hq.platform.application.resource_operations import end
from hq.platform.application.restart_flow import RESTART, ask_due
from hq.platform.application.run_evidence import RunEvent, TaskOutcome
from hq.platform.application.run_outcome import OUTCOME, Ending, ended_as
from hq.platform.application.security import (
    MCP_INTERFACE,
    Principal,
    cli_principal,
    internal_principal,
    web_principal,
)
from hq.platform.application.sequences import declared
from hq.platform.application.tokens import token_principal
from hq.platform.core import bindings
from hq.platform.core.audit import stamped
from hq.platform.core.models import UpstreamReading

from . import docker, doors
from .agents import CLAIMS, assistant_claims, placed, ruled, signed_in
from .infra import HEALTHY
from .names import (
    APPLY_REVISION,
    CONTAINERS,
    EDGE,
    EDGE_CONTAINER,
    EDGE_CONTAINERS,
    FIREWALL,
    GITHUB_LOGIN,
    MACHINE,
    back,
    hexed,
    share,
    stamp,
)
from .preview import PREVIEW
from .sweep import amend, answered
from .work import APP_ACCOUNT, landed, late_reading

# The automation worker, as it names itself when it claims.
WORKER = "playbook-worker"
CLAIMS_RUNS = ((OPERATION_KIND, "run"),)
CLAIMS_SCANS = ((SOURCE_KIND, "scan"),)
# The namespace a run's id is drawn from, with its idempotency key.
_RUNS = uuid5(NAMESPACE_URL, "https://example.com/runs")
_APPLIES = uuid5(NAMESPACE_URL, "https://example.com/applies")
_FIXES = uuid5(NAMESPACE_URL, "https://example.com/fixes")
_APPROVED = uuid5(NAMESPACE_URL, "https://example.com/approved")
_FLUSHING = uuid5(NAMESPACE_URL, "https://example.com/flushing-cache")
_ELSEWHERE = uuid5(NAMESPACE_URL, "https://example.com/released-elsewhere")

CACHE_FLUSH = "homelab.cache_flush"
DISK_REPORT = "homelab.disk_report"
PACKAGE_UPGRADE = "homelab.package_upgrade"
# The example repository the host names as its source, and the commit its scan reads.
SOURCE_REPOSITORY = "example/playbooks"
REVISION = hexed("playbooks", "revision", length=40)


def procedure(name: str, role: str, declaration: dict[str, Any], **found: Any) -> dict[str, Any]:
    """One procedure as the worker's scan reports it (``ScannedProcedure``):
    what its sidecar declares, and what ``found`` says Ansible does."""

    return {
        "sidecar": f"playbooks/{name}.hq.yml",
        "playbook": f"playbooks/{name}.yml",
        "declaration": {"target_kinds": ["machine"], **declaration},
        "roles": [{"role": role, "argument_spec": found.pop("argument_spec")}],
        "pulled_in": [],
        "preconditions": [],
        "verification": [],
        "problems": [],
        **found,
    }


PROCEDURES = (
    procedure(
        "cache_flush",
        "cache",
        {
            "id": CACHE_FLUSH,
            "effect": "infrastructure_change",
            "timeout_seconds": 300,
            "retry": "observe_first",
            "recovery": ["The cache refills as it is read. If it stays empty, its service's journal says why."],
        },
        title="Empty a cache",
        preconditions=["The cache's service is running on the machine."],
        verification=["The cache reports no entries."],
        argument_spec={
            "short_description": "Empty one cache",
            "options": {
                "cache": {
                    "type": "str",
                    "choices": ["web", "api"],
                    "default": "web",
                    "description": "The cache to empty.",
                }
            },
        },
    ),
    procedure(
        "disk_report",
        "disk",
        {
            "id": DISK_REPORT,
            "effect": "read",
            "timeout_seconds": 60,
            "retry": "safe",
            "recovery": ["Nothing changes, so nothing needs recovering."],
            "readings": ["host.filesystem", "host.health"],
            "inputs": {"mount": {"pattern": "^/[A-Za-z0-9/_.-]*$", "max_length": 200}},
        },
        title="Report a mount's use",
        preconditions=["The mount point exists on the machine."],
        verification=["The report names the mount's size and use."],
        argument_spec={
            "short_description": "Report one mount",
            "options": {"mount": {"type": "path", "default": "/", "description": "The mount point to report on."}},
        },
    ),
    procedure(
        "package_upgrade",
        "packages",
        {
            "id": PACKAGE_UPGRADE,
            "effect": "infrastructure_change",
            "privilege": "package_admin",
            "timeout_seconds": 1800,
            "retry": "never",
            "recovery": ["Pin the package back to its last version and restart what uses it."],
        },
        title="Upgrade packages",
        preconditions=["The machine's package index is reachable."],
        verification=["Every package asked for is upgraded."],
        argument_spec={
            "short_description": "Upgrade the machine's packages",
            "options": {
                "security_only": {
                    "type": "bool",
                    "default": True,
                    "description": "Whether to apply only security updates.",
                }
            },
        },
    ),
    procedure(
        "reboot_verify",
        "uptime",
        {
            "id": "homelab.reboot_verify",
            "effect": "read",
            "timeout_seconds": 60,
            "retry": "safe",
            "recovery": ["Nothing to recover. It only reads, so run it again."],
            "investigates": ["reboot-pending"],
            "readings": ["host.boot"],
        },
        title="Check a machine came back",
        argument_spec={"short_description": "Read how the machine started", "options": {}},
    ),
)


def _files(procedures: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Each file of a commit holding ``procedures``, by its object id."""

    paths = {"README.md"}
    for each in procedures:
        paths |= {each["sidecar"], each["playbook"]}
        for role in each["roles"]:
            paths |= {f"roles/{role['role']}/{file}" for file in ("tasks/main.yml", "meta/argument_specs.yml")}
    return {path: hashlib.sha1(path.encode(), usedforsecurity=False).hexdigest() for path in paths}


# The profiles of the worker's logins: the read account's, and each
# privilege a commit of the example repository names.
PROFILES = ("read", "cache_admin", "package_admin")


def _reaches() -> list[dict[str, str]]:
    """The worker's logins: each machine HQ manages, as each profile. A
    person's own laptop or phone has no runner connection."""

    return [
        {"machine": machine.name, "profile": profile}
        for machine in machine_catalog()
        if machine.is_server
        for profile in PROFILES
    ]


def catalog(
    procedures: tuple[dict[str, Any], ...] = PROCEDURES,
    revision: str = REVISION,
    *,
    moved: Mapping[str, str] = frozendict(),
    **found: Any,
) -> dict[str, Any]:
    """The example repository as the worker's scan reports it (``SourceCatalog``),
    each file of ``moved`` at the object id it names."""

    return {
        "repository": SOURCE_REPOSITORY,
        "branch": "main",
        "revision": revision,
        "verification": {"verified": True, "reason": "valid", "author": GITHUB_LOGIN},
        "procedures": [dict(procedure) for procedure in procedures],
        "files": [{"path": path, "object": name} for path, name in sorted({**_files(procedures), **moved}.items())],
        "unpinned": [],
        "reaches": [],
        **found,
    }


def _commit(message: str) -> str:
    """A later commit of the example repository, named by what it changed."""

    return hashlib.sha1(message.encode(), usedforsecurity=False).hexdigest()


def _moved(procedure: dict[str, Any], *, declared: dict[str, Any] | None = None, **found: Any) -> dict[str, Any]:
    """``procedure`` as a later commit declares it: its declaration's terms in
    ``declared`` replaced, and what the scan found in ``found``."""

    return {**procedure, "declaration": {**procedure["declaration"], **(declared or {})}, **found}


def _renamed(procedure: dict[str, Any], name: str, **found: Any) -> dict[str, Any]:
    """A new procedure the repository grew from ``procedure``: its files and id named ``name``."""

    declared = {"id": f"homelab.{name}", **found.pop("declared", {})}
    return _moved(
        procedure, declared=declared, sidecar=f"playbooks/{name}.hq.yml", playbook=f"playbooks/{name}.yml", **found
    )


_FLUSH, _REPORT, _UPGRADE, _VERIFY = PROCEDURES
# The newest commit: emptying a cache escalates now, the disk role grows a
# procedure that frees space, so adopting it widens what a run may do, and
# the upgrade leaves the repository; reading a mount's use stays as it is.
WIDENED = (
    _moved(_FLUSH, declared={"privilege": "cache_admin"}),
    _REPORT,
    _renamed(
        _REPORT,
        "disk_cleanup",
        declared={
            "effect": "infrastructure_change",
            "retry": "never",
            "timeout_seconds": 600,
            "recovery": ["Deleted files are gone; restore any still needed from the machine's last backup."],
            "fixes": ["filesystem-nearly-full"],
        },
        title="Free space on <mount>",
        preconditions=["The mount point exists on the machine, and its old logs and caches may be deleted."],
        verification=["The mount has more free space than before the run."],
        roles=[
            {
                **_REPORT["roles"][0],
                "argument_spec": {
                    "short_description": "Free space on one mount",
                    "options": {
                        "mount": {"type": "path", "default": "/", "description": "The mount point to free space on."}
                    },
                },
            }
        ],
    ),
    _VERIFY,
)
WIDENED_REVISION = _commit("Escalate the cache flush; add a disk cleanup; retire the upgrade.")
# The commit before it, which HQ can't adopt: it holds a plugins directory,
# its upgrade names a role the repository does not hold, said as the
# worker's scan says it (``hq_runner.ansible.role_spec``), and a new cache
# change declares neither preconditions nor verification.
UNREADY = (
    _FLUSH,
    _REPORT,
    _VERIFY,
    _moved(_UPGRADE, problems=["Role packages_v2 is missing. Add it at roles/packages_v2/ in the repository."]),
    _renamed(_FLUSH, "cache_warm", title="Warm a cache", preconditions=[], verification=[]),
)
UNREADY_REVISION = _commit("Move the upgrade onto a new role; add a cache warm.")
# A commit after the estate's with two changes HQ can adopt, the flush's and
# the new disk cleanup, and the cache warm, which it can't.
PARTLY = (*WIDENED, _UPGRADE, UNREADY[-1])
PARTLY_REVISION = _commit("Escalate the cache flush; add a disk cleanup and a cache warm.")
UNREADY_PLUGINS = [{"path": "collections", "kind": "plugins"}]


def _scanned(key: str, found: dict[str, Any] | MISSING, message: str, ago: timedelta | None = None) -> OperationRequest:
    """A scan HQ asked for as the repository's default branch moved, once
    for ``key``, claimed by its worker and reported: reading ``found``, or
    failing with ``message`` when it found nothing. Asked ``ago``, with
    every row it writes dated so, or now when not given, so the estate's
    scans read on Runs in the order they tell."""

    at = back(ago, key) if ago is not None else None
    # Each profile's worker reached HQ a moment ago, so what is asked of it is taken.
    for profile in PROFILES:
        note_automation(profile)
    with stamped(lambda *_: {"created_at": at} if at is not None else None):
        # Asked as a sweep's report asks it, by HQ itself.
        hq = internal_principal(doors.CONTROLLER)
        with doors.controller("sweep"), bindings.audit_operation(operation=SCAN, principal=hq):
            queued = queue_scan(principal=hq, once=key)
        with doors.controller("claim"):
            claimed = claim_next_operation(WORKER, capabilities=CLAIMS_SCANS)["operation"]
        if queued is None or claimed is None or claimed["id"] != str(queued.pk):
            raise RuntimeError("The estate's scan was not the one its worker claimed.")
        scan = OperationRequest.objects.get(pk=queued.pk)
        report = ControllerReport(
            success=found is not MISSING,
            observed_generation=scan.input["generation"],
            message=message,
            catalog=MISSING
            if found is MISSING
            else TypeAdapter(SourceCatalog).validate_python({**found, "reaches": _reaches()}),
        )
        with doors.controller("report"):
            report_operation(claimed["id"], report, controller_id=WORKER)
    if at is not None:
        OperationRequest.objects.filter(pk=scan.pk).update(created_at=at, updated_at=at)
        _dated(scan.pk, at)
        SourceProposal.objects.filter(operation=scan).update(created_at=at, updated_at=at)
    scan.refresh_from_db()
    return scan


def adopted(person: Principal) -> None:
    """The example repository scanned by its worker, and what it found
    adopted by ``person``."""

    _adopt(_scanned("example-scan", catalog(), "Read the playbooks.", timedelta(days=45)), person)


def _adopt(scan: OperationRequest, person: Principal) -> None:
    """What ``scan`` found, adopted by ``person`` the day it was read."""

    adopted_at = scan.created_at + timedelta(hours=1)
    with stamped(lambda *_: {"created_at": adopted_at}):
        pressed(ADOPT, {"proposal": scan.result["proposal"]}, person=person, key=f"example-adopt-{scan.pk}")
    AdoptedCatalog.objects.filter(proposal_id=scan.result["proposal"]).update(
        created_at=adopted_at, updated_at=adopted_at
    )
    # Each procedure's record was written by that adoption.
    ManagedResource.objects.filter(kind=OPERATION_KIND, created_at__gt=adopted_at).update(
        created_at=adopted_at, updated_at=adopted_at
    )
    # A seed's transaction has not committed, so this process reads what it adopted now.
    catch_up()


APPS_APPLY = "homelab.apps_apply"
# What a playbook reads beyond its own files where it says so: the variables beside it.
_VARIABLES = {"paths": ["playbooks/group_vars/**", "playbooks/host_vars/**"]}


def _at_commit(name: str, playbook: str, hosts: tuple[str, ...], **declared: Any) -> dict[str, Any]:
    """A procedure that applies one commit of the default branch on ``hosts``:
    ``declared`` holds what sets it apart (its id, recovery, readings, title,
    verification and words), and the rest is what every such procedure says."""

    title, verification, words = declared.pop("title"), declared.pop("verification"), declared.pop("words")
    return procedure(
        name,
        playbook,
        {
            "effect": "infrastructure_change",
            "timeout_seconds": 900,
            "retry": "observe_first",
            **declared,
            "hosts": list(hosts),
            "inputs": {"revision": {"pattern": "^[0-9a-f]{40}$", "max_length": 40}},
        },
        title=title,
        preconditions=["The commit is on the default branch."],
        verification=verification,
        argument_spec={
            "short_description": words,
            "options": {"revision": {"type": "str", "required": True}},
        },
    )


def _apply(hosts: tuple[str, ...]) -> dict[str, Any]:
    """The procedure that applies a merged app update: it fixes an image
    update and takes the commit to apply, written for ``hosts``."""

    return _at_commit(
        "apps_apply",
        "apps",
        hosts,
        id=APPS_APPLY,
        recovery=["Run it again; each app converges to its pins."],
        fixes=["container-image-update"],
        readings=["apps.pull", "apps.receipt"],
        delegates_to=[] if EDGE in hosts else [EDGE],
        **_VARIABLES,
        title="Apply the apps' pins",
        verification=["Each app runs the image its Compose file pins."],
        words="Apply the apps at one commit",
    )


def applies_updates(person: Principal, hosts: tuple[str, ...]) -> None:
    """A later commit of the example repository that adds the playbook
    applying app updates on ``hosts``, scanned and adopted by ``person``."""

    found = catalog((*PROCEDURES, _apply(hosts)), APPLY_REVISION)
    _adopt(_scanned("example-scan-apply", found, "Read the playbooks.", timedelta(days=2)), person)
    with numbered(_APPLIES):
        _applying(person, hosts[0])


RESTART_REVISION = _commit("Restart a machine an update waits on.")
_RESTART = procedure(
    "restart",
    "reboot",
    {
        "id": "homelab.restart",
        "effect": "infrastructure_change",
        "timeout_seconds": 900,
        "retry": "observe_first",
        "recovery": ["Start the machine from its console if it does not answer again."],
        "fixes": ["reboot-pending"],
    },
    title="Restart for a waiting update",
    preconditions=["Nothing on the machine holds off a restart."],
    verification=["The machine answers again and waits on no restart."],
    argument_spec={"short_description": "Restart the machine", "options": {}},
)


def restarts(person: Principal) -> None:
    """A later commit of the example repository that adds the playbook
    restarting a machine an update waits on, scanned and adopted by ``person``."""

    found = catalog((*PROCEDURES, _RESTART), RESTART_REVISION)
    _adopt(_scanned("example-scan-restart", found, "Read the playbooks.", timedelta(days=2)), person)


_SCHEDULE_RESTART = procedure(
    "restart_schedule",
    "reboot",
    {
        "id": "homelab.restart_schedule",
        "effect": "infrastructure_change",
        "timeout_seconds": 300,
        "retry": "safe",
        "recovery": ["Cancel it on the machine with shutdown -c."],
        "fixes": ["reboot-pending"],
        "inputs": {"restart_schedule_at": {"pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$", "max_length": 5}},
    },
    title="Schedule a restart",
    preconditions=["Nothing on the machine holds off a restart."],
    verification=["The machine reports the restart scheduled."],
    argument_spec={
        "short_description": "Schedule a restart",
        "options": {"restart_schedule_at": {"type": "str", "required": True, "description": "When, as hh:mm."}},
    },
)


def _applying(person: Principal, host: str) -> None:
    """The applier's run on ``host``, asked by ``person`` once the estate's
    working and waiting runs there ended, which applied its commit; nothing
    holds the applier after it, so each update it applies is offered its press."""

    _freed(host)
    applier = operation_registry()[APPS_APPLY]
    _asked(
        applier,
        host,
        person,
        timedelta(hours=2),
        _reported(APPLIED),
        approver=person,
        parameters={"revision": APPLY_REVISION},
    )


def released_elsewhere(person: Principal, app: str) -> None:
    """The applier's last pull on the server, asked by ``person`` an hour
    ago, of a commit moving only ``app``: another playbook releases it
    there, so the pull left every app it states as it ran."""

    revision = hexed("apps", app, length=40)
    others = [{**release, "changed": False} for release in RELEASES if release["project"] != app]
    unmoved = Ended(
        Ending.SUCCEEDED,
        events=(("Fetch the commit", "ok", ""), ("Keep each app that runs as the commit says", "ok", "")),
        readings={"apps.pull": others, "apps.receipt": [_receipt(revision, others)]},
    )
    _freed(MACHINE)
    with numbered(_ELSEWHERE):
        _asked(
            operation_registry()[APPS_APPLY],
            MACHINE,
            person,
            timedelta(hours=1),
            _reported(unmoved),
            approver=person,
            parameters={"revision": revision},
        )


def flushing_cache(person: Principal) -> None:
    """The cache flush asked on the server by ``person`` six minutes ago, once
    the runs there ended, and taken by its worker, so an update applied
    there waits behind it."""

    _freed(MACHINE)
    with numbered(_FLUSHING):
        _asked(operation_registry()[CACHE_FLUSH], MACHINE, person, timedelta(minutes=6), _working(()), approver=person)


def _freed(host: str) -> None:
    """The estate's run working on ``host`` ended and those waiting there
    called off, so the next one asked there is its worker's next claim."""

    on_host = OperationHost.objects.filter(host=host).select_related("operation")
    for held in on_host.filter(operation__state=OperationRequest.State.CLAIMED):
        _reported(DONE)(held.operation)
    for held in on_host.filter(operation__state=OperationRequest.State.QUEUED):
        end(held.operation, OperationRequest.State.CANCELLED, {OUTCOME: ended_as(Ending.CANCELLED)})


HOST_APPLY = "homelab.host_apply"
HOST_REVISION = _commit("Preview host.yml at each head of main.")
# The head of the example repository before its newest, its newest, which
# changes a role the host's own unit plays, and one since that moves only the pin of
# an app the pull releases.
EARLIER_HEAD = hexed("playbooks", "earlier head", length=40)
NEWEST_HEAD = hexed("playbooks", "newest head", length=40)
PINNED_HEAD = hexed("playbooks", "pinned head", length=40)
_SETUP_CHANGED = "Rotate the journal by size (#42)"
_HEADS = uuid5(NAMESPACE_URL, "https://example.com/heads")
_HELD_HEAD = uuid5(NAMESPACE_URL, "https://example.com/held-head")
_UNTOLD_HEAD = uuid5(NAMESPACE_URL, "https://example.com/untold-head")
_APPLYING_HEAD = uuid5(NAMESPACE_URL, "https://example.com/applying-head")
_ASKED_HEAD = uuid5(NAMESPACE_URL, "https://example.com/asked-head")
_SETTING_HEAD = uuid5(NAMESPACE_URL, "https://example.com/setting-head")
_REJECTED_HEAD = uuid5(NAMESPACE_URL, "https://example.com/rejected-head")
_BARRED_HEAD = uuid5(NAMESPACE_URL, "https://example.com/barred-head")
_STALE = uuid5(NAMESPACE_URL, "https://example.com/stale-preview")
# An app's Compose file, which the pull releases and no playbook reads, the
# role of the playbook HQ previews at each head, and one that only the unit
# it starts on the host plays, from the commit it is handed.
RELEASED = "compose/photos/compose.yaml"
# What the setup renders into the folder of another, so it sets up what the apps stand on.
RENDERED = "compose/forgejo/app.ini.j2"
# The variables file every playbook of the repository reads.
APPS_VARIABLES = "playbooks/group_vars/all.yml"
HOST_ROLE = "roles/host/tasks/main.yml"
SETUP_ROLE = "roles/journal/tasks/main.yml"
APPS_ROLE = "roles/apps/tasks/main.yml"
# The apps the newest head changes where the playbooks' repository holds them, one on each machine.
CHANGED_APPS = ("forgejo", EDGE_CONTAINER)
_COMPOSED = {f"compose/{app}/compose.yaml": "changed" for app in CHANGED_APPS}
# One HQ knows no release of.
UNREAD_APP = "relay"
_SETUP = {SETUP_ROLE: "changed"}
# An app whose release reads a setting of its Compose file, and its words, which none does.
SETTING_APP = "jellyfin"
SETTING = {"compose/jellyfin/compose.yaml": "read-only"}
_WORDS = {"compose/jellyfin/README.md": "written"}
DISK_ROLE = "roles/disk/tasks/main.yml"


def _host_apply(hosts: tuple[str, ...]) -> dict[str, Any]:
    """The procedure HQ previews at each head of its branch, written for ``hosts``."""

    return _at_commit(
        "host_apply",
        "host",
        hosts,
        id=HOST_APPLY,
        recovery=["Run it again at the same commit; each task converges."],
        readings=["host.recap"],
        previews_head=True,
        paths=["**", "!compose/**", "compose/**/*.j2", f"!{APPS_ROLE}"],
        title="Apply host.yml at a commit",
        verification=["host.yml ends with no task failed."],
        words="Apply host.yml at one commit",
    )


def _host_catalog(revision: str, *also: dict[str, Any], **changed: str) -> dict[str, Any]:
    """The example repository at ``revision`` with the procedure HQ previews
    at each head and those of ``also``, its files by their object ids, each of ``changed`` (a
    path's object by its name) moved since the commit it was adopted at."""

    procedures = (
        *(_moved(procedure, declared=_VARIABLES) for procedure in PROCEDURES),
        _host_apply((MACHINE,)),
        *also,
    )
    moved = {RELEASED: "", RENDERED: "", APPS_VARIABLES: "", **changed}
    named = {path: hexed("playbooks", path, name, length=40) for path, name in moved.items()}
    return catalog(
        procedures, revision, moved={**{each["path"]: each["object"] for each in FIREWALL["files"]}, **named}
    )


def _source_read() -> None:
    """The playbooks' repository read at the commit its playbook was adopted from."""

    known = next(record for record in amend(REPOSITORY_KIND) if record["repository"] == "example/homelab")
    read = {**known, "repository": SOURCE_REPOSITORY, "url": f"https://github.com/{SOURCE_REPOSITORY}", "history": []}
    # Its firewall is a list there, beside the playbook that sets it up.
    amend(REPOSITORY_KIND, read, change={"firewalls": []}, repository=known["repository"])
    _head_read(HOST_REVISION, "Preview host.yml at each head of main (#40)")


def _head_read(head: str, subject: str, *apps: str, **moved: Any) -> None:
    amend(
        REPOSITORY_KIND,
        change=lambda each: {**each, **landed(each, head, subject, *apps, **moved)},
        repository=SOURCE_REPOSITORY,
    )


def _apps_beside(person: Principal, *unread: str) -> None:
    """The apps' Compose files held beside the playbooks, and each machine's
    apps released at the commit the playbooks were adopted from, but
    ``unread`` on the edge machine (``_edge_released``)."""

    held = [f"compose/{app}/compose.yaml" for app, _ports, _image in EDGE_CONTAINERS]
    amend(REPOSITORY_KIND, change={"compose": []}, repository="example/homelab")
    amend(
        REPOSITORY_KIND,
        change=lambda each: {**each, "compose": [*each["compose"], *held]},
        repository=SOURCE_REPOSITORY,
    )
    amend(STACK_KIND, *({**docker.stack(app), "host": EDGE} for app, _ports, _image in EDGE_CONTAINERS))
    _freed(EDGE)
    ended = _reported(released(CHANGED_APPS[0], HOST_REVISION))
    _release_ran(person, MACHINE, HOST_REVISION, timedelta(hours=18), ended)
    _edge_released(person, HOST_REVISION, timedelta(hours=17), *unread)


def _edge_released(person: Principal, revision: str, ago: timedelta, *unread: str) -> None:
    """The edge machine's apps released ``ago`` at ``revision``, and each of ``unread``, which HQ knows no release of, not."""

    said = {**RELEASES[-1], "changed": False}
    apps = [{**said, "project": app, "service": app, "image": image} for app, _ports, image in EDGE_CONTAINERS]
    apps += [{**said, "project": app, "service": app, "result": "failed"} for app in unread]
    readings = {"apps.pull": apps, "apps.receipt": [_receipt(revision, apps)]}
    _release_ran(person, EDGE, revision, ago, _reported(Ended(Ending.SUCCEEDED, readings=readings)))


def _release_ran(
    person: Principal, host: str, revision: str, ago: timedelta, ended: Callable[[OperationRequest], None]
) -> None:
    """``person``'s own run of the playbook that releases apps, on ``host`` at ``revision``."""

    manifest = operation_registry()[APPS_APPLY]
    _asked(manifest, host, person, ago, ended, approver=person, parameters={"revision": revision})


def _heads_previewed(
    person: Principal,
    ended: Ended,
    *,
    releases: bool = False,
    unread: tuple[str, ...] = (),
    composed: bool = False,
    settings: bool = False,
    adopts: bool = False,
    varies: bool = False,
) -> None:
    """The procedure HQ previews at each head adopted by ``person`` on the
    server, and HQ's own preview ended as ``ended`` at the head before the
    newest and again at the newest, which changed what its unit sets up and
    asked for no adoption; given ``releases``, apps of both machines too (``CHANGED_APPS``), beside those ``unread``,
    and given ``composed``, by their Compose files; given ``settings``, the two change an app's setting and then its words instead (``SETTING``); given
    ``adopts``, the newest changes HQ's playbooks too: its own role, and what the cache flush escalates to; given
    ``varies``, a variables file every playbook reads."""

    also = (_apply((MACHINE, EDGE)),) if releases else ()
    found = _host_catalog(HOST_REVISION, *also)
    _adopt(_scanned("example-scan-host-apply", found, "Read the playbooks.", timedelta(days=1)), person)
    _freed(MACHINE)
    _source_read()
    # HQ previews a head by itself only from a commit a run of its playbook started at.
    _head_ran(person, HOST_REVISION, _reported(HOST_CHANGES), check=True, ago=timedelta(hours=22))
    if releases:
        _apps_beside(person, *unread)
    previews = OperationRequest.objects.filter(
        resource__key=resource_key(HOST_APPLY), state=OperationRequest.State.QUEUED
    )
    setup = {**_SETUP, **_COMPOSED} if composed else _SETUP
    heads: tuple[tuple[str, str, timedelta, dict[str, str], tuple[str, ...]], ...] = (
        (EARLIER_HEAD, "Keep the journal for 30 days (#41)", timedelta(hours=6), {}, ()),
        (NEWEST_HEAD, _SETUP_CHANGED, timedelta(hours=3), setup, CHANGED_APPS if releases else ()),
    )
    if settings:
        app = (SETTING_APP,)
        heads = (
            (EARLIER_HEAD, "Mount Jellyfin's library read-only (#41)", timedelta(hours=6), SETTING, app),
            (NEWEST_HEAD, "Say where Jellyfin's library is kept (#42)", timedelta(hours=3), {**SETTING, **_WORDS}, app),
        )
    for head, subject, ago, changed, brought in heads:
        _head_read(head, subject, *brought)
        widens = adopts and head == NEWEST_HEAD
        moved = (
            {HOST_ROLE: "changed"} if widens else {APPS_VARIABLES: "changed"} if varies and head == NEWEST_HEAD else {}
        )
        found = _host_catalog(head, *also, **changed, **moved)
        if widens:
            flush = {CACHE_FLUSH: {"privilege": "cache_admin"}}
            found["procedures"] = [
                _moved(each, declared=flush.get(each["declaration"]["id"])) for each in found["procedures"]
            ]
        scan = _scanned(f"example-scan-{head}", found, "Read the playbooks.", ago)
        if bool(judged(scan.result["proposal"]).changes) != bool(moved):
            raise RuntimeError("A commit waits to be adopted only where it changes what HQ's worker reads.")
        for run in previews.order_by("created_at"):
            OperationRequest.objects.filter(pk=run.pk).update(created_at=scan.created_at, updated_at=scan.created_at)
            _carry_out(run, scan.created_at, _reported(ended))
        # While its records still tell of it, before the next head takes its place.
        date_instances()


def heads_in_sync(person: Principal) -> None:
    """The procedure HQ previews at each head adopted by ``person``, its machine as the newest head says."""

    _heads_previewed(person, HOST_IN_SYNC)


def previewed(wrote: str, *recaps: dict[str, Any]) -> Ended:
    """A run of the host playbook that passed, by what it ``wrote`` and what it stated of each machine."""

    return replace(HOST_CHANGES, preview=wrote, readings={"host.recap": [*recaps]})


def head_lands(head: str, subject: str, ended: Ended, *, ago: timedelta, files: Mapping[str, str]) -> None:
    """A commit landed on the playbooks' repository ``ago`` with
    ``files`` at other objects: its scan, HQ's preview at it, ended as
    ``ended``, and the apply that starts where one does, ended the same."""

    _head_read(head, subject)
    found = _host_catalog(head, **_SETUP)
    found["files"] = [{**each, "object": files.get(each["path"], each["object"])} for each in found["files"]]
    scan = _scanned(f"example-scan-{head}", found, "Read the playbooks.", ago)
    queued = OperationRequest.objects.filter(
        resource__key=resource_key(HOST_APPLY), state=OperationRequest.State.QUEUED
    )
    at = scan.created_at
    for checks in (True, False):
        for run in queued.filter(input__has_key="check") if checks else queued.exclude(input__has_key="check"):
            OperationRequest.objects.filter(pk=run.pk).update(created_at=at, updated_at=at)
            _carry_out(run, at, _reported(ended if checks else replace(ended, events=HOST_APPLIED.events)))
            at = OperationRequest.objects.get(pk=run.pk).completed_at or at


def scan_waits(owner, head: str, subject: str) -> None:
    """A commit landed on the playbooks' repository while their worker is at
    a run ``owner`` asked for on another machine (``working``), so its scan waits for that to end."""

    working(owner, EDGE)
    _head_read(head, subject)
    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"), bindings.audit_operation(operation=SCAN, principal=hq):
        if queue_scan(principal=hq, once=f"example-scan-{head}") is None:
            raise RuntimeError("The estate's scan was not queued.")


def head_applying(person: Principal, stand: str) -> None:
    """HQ's preview of the newest head passed with changes
    (``_heads_previewed``), and the apply ``person`` pressed from it four
    minutes ago runs on the server while ``stand`` is "applying" or failed
    ("apply-failed"); else it is done, and the release of the apps that head
    changes stands as ``stand`` says: under way, done, failed, failed and
    then run by hand on each machine ("release-settled") or its head applied
    by hand again ("release-reapplied"), or refused for what happens while the
    apply runs, and then replaced by the preview of a newer head
    ("release-replaced")."""

    failed = _reported(released("jellyfin", NEWEST_HEAD, failed=CHANGED_APPS[0]))
    releases = {
        "releasing": _working(((PULL_TASK, "started", f"{CHANGED_APPS[0]}: pull (1 of 2)"),)),
        "released": _reported(released(CHANGED_APPS[0], NEWEST_HEAD)),
        "release-failed": failed,
        "release-settled": failed,
        "release-reapplied": failed,
    }
    refuses = {
        "release-readopted": lambda: _releaser_moved(person),
        "release-replaced": lambda: _releaser_moved(person),
    }
    with numbered(_APPLYING_HEAD):
        _heads_previewed(person, HOST_CHANGES, releases=stand != "applying")
        run = _applied_from(_previews().latest("created_at"), person)
        at, began = run.created_at, _working(((HOST_TASK, "started", ""),))
        if stand == "release-unnamed":
            # The worker does one run at a time, so this one, asked first, ends before the apply starts.
            _edge_released(person, HOST_REVISION, timedelta(minutes=5), UNREAD_APP)
        if stand in refuses:
            _carry_out(run, at, began)
            refuses[stand]()
        _carry_out(
            run,
            at,
            {"applying": began, "apply-failed": _reported(HOST_FAILED)}.get(stand, _reported(HOST_APPLIED)),
        )
        if stand in releases:
            release = OperationRequest.objects.get(instance=run.instance, resource__key=resource_key(APPS_APPLY))
            at = timezone.now() - timedelta(minutes=1)
            OperationRequest.objects.filter(pk=release.pk).update(created_at=at, updated_at=at)
            _carry_out(release, at, releases[stand])
        if stand == "release-settled":
            by_hand = _reported(released(CHANGED_APPS[0], NEWEST_HEAD))
            _release_ran(person, MACHINE, NEWEST_HEAD, timedelta(seconds=30), by_hand)
            _edge_released(person, NEWEST_HEAD, timedelta(seconds=20))
            with doors.controller("sweep"):
                close_ended()
        elif stand == "release-reapplied":
            _head_ran(person, NEWEST_HEAD, began)
        elif stand == "release-replaced":
            newer = hexed("playbooks", "after the release", length=40)
            _head_read(newer, "Keep the journal for 60 days (#46)")
            _head_ran(person, newer, _reported(HOST_CHANGES), check=True)


def _head_ran(
    person: Principal,
    head: str,
    ended: Callable[[OperationRequest], None],
    *,
    check: bool = False,
    ago: timedelta = timedelta(seconds=30),
) -> None:
    """``person``'s own run of the playbook HQ previews, or preview of it, at ``head``, ``ago``."""

    manifest = operation_registry()[HOST_APPLY]
    _asked(manifest, MACHINE, person, ago, ended, approver=person, parameters={"revision": head}, check=check)


def _applied_from(preview: OperationRequest, person: Principal) -> OperationRequest:
    """The apply ``person`` pressed four minutes ago from ``preview``."""

    at = timezone.now() - timedelta(minutes=4)
    with stamped(lambda *_: {"created_at": at}), doors.request(f"/commands/{APPLY_PREVIEW}/"):
        answer = _ran(
            APPLY_PREVIEW, dict(applies_all(preview).sends), principal=person, key=f"example-apply-{preview.pk}"
        )
    OperationRequest.objects.filter(pk=answer["operation"]["id"]).update(created_at=at, updated_at=at)
    return OperationRequest.objects.get(pk=answer["operation"]["id"])


def apply_failed(person: Principal) -> None:
    """The apply ``person`` pressed from HQ's newest preview, failed."""

    run = _applied_from(_previews().latest("created_at"), person)
    _carry_out(run, run.created_at, _reported(HOST_FAILED))


def _releaser_moved(person: Principal) -> None:
    """The playbook that releases apps adopted anew, at a commit that changes its role alone."""

    procedures, moved = SourceProposal.objects.latest("pk").procedures, {**_SETUP, APPS_ROLE: "changed"}
    found = _host_catalog(hexed("playbooks", "releaser moved", length=40), *procedures[-1:], **moved)
    _adopt(_scanned("example-scan-releaser", found, "Read the playbooks.", timedelta(minutes=70)), person)


def head_barred(person: Principal) -> None:
    """The agent's apply of the newest head (``head_asked``) approved by
    ``person`` and done, the agent barred from releasing apps meanwhile."""

    head_asked(person)
    with numbered(_BARRED_HEAD):
        held = ApprovalRequest.objects.filter(capability=APPLY_PREVIEW).latest("created_at")
        with doors.page("approvals:request", approval_id=held.pk):
            answer = _ran(APPROVE, {"approval_id": str(held.pk)}, principal=person, key="example-approve-head")
        run = OperationRequest.objects.get(pk=answer["result"]["operation"]["id"])
        ruled(None, capability_name(APPS_APPLY), CapabilityRule.Rule.DENY)
        _carry_out(run, run.created_at, _reported(HOST_APPLIED))


def head_asked(person: Principal, *, composed: bool = False) -> None:
    """HQ's preview of the newest head passed with changes
    (``_heads_previewed``) since ``person`` last applied the playbook, and the
    agent's apply of it, with the release of the apps it changes, is held."""

    agent = token_principal(CLAIMS, MCP_INTERFACE)
    with numbered(_ASKED_HEAD):
        _heads_previewed(person, BOTH_CHANGE if composed else HOST_CHANGES, releases=True, composed=composed)
        manifest, ago, at = operation_registry()[HOST_APPLY], timedelta(hours=20), {"revision": HOST_REVISION}
        _asked(manifest, MACHINE, person, ago, _reported(DONE), approver=None, parameters=at)
        with doors.mcp():
            observe(agent)
            asked = {"operation_id": str(_previews().latest("created_at").pk)}
            doors.held(run_capability(APPLY_PREVIEW, asked, principal=agent, idempotency_key="example-apply-head"))


def app_ahead_of_setup(person: Principal) -> None:
    """The newest head changes what sets both machines up and an app of each
    (``head_asked``), and a head since, which no playbook reads, a third app."""

    head_asked(person, composed=True)
    _head_read(PINNED_HEAD, "Mount Jellyfin's library read-only (#43)", SETTING_APP)
    found = _host_catalog(PINNED_HEAD, _apply((MACHINE, EDGE)), **_SETUP, **_COMPOSED, **SETTING)
    _scanned("example-scan-pinned", found, "Read the playbooks.", timedelta(minutes=30))


def head_unread(person: Principal) -> None:
    """HQ's preview of the newest head passed with changes, for ``person`` to
    apply, the edge machine releasing an app HQ knows no release of."""

    with numbered(_APPLYING_HEAD):
        _heads_previewed(person, HOST_CHANGES, releases=True, unread=(UNREAD_APP,))


def setting_changed(person: Principal) -> None:
    """An app's setting changed at the head before the newest and its words
    at the newest (``_heads_previewed``), its image as it runs and its setup
    in sync: its release waits for ``person``, and the agent's ask of it is held."""

    agent = token_principal(CLAIMS, MCP_INTERFACE)
    with numbered(_SETTING_HEAD):
        _heads_previewed(person, HOST_IN_SYNC, releases=True, settings=True)
        asked = {"repository": SOURCE_REPOSITORY, "app": SETTING_APP, "head_sha": NEWEST_HEAD}
        with doors.mcp():
            observe(agent)
            doors.held(run_capability(APPLY_UPDATE, asked, principal=agent, idempotency_key="example-apply-setting"))


def head_untold(person: Principal) -> None:
    """HQ's preview of the newest head passed (``_heads_previewed``), its
    recap left out of its worker's report, so nothing says what would change."""

    with numbered(_UNTOLD_HEAD):
        _heads_previewed(person, HOST_UNTOLD)


def head_superseded(person: Principal) -> None:
    """HQ's own preview failed at the newest head (``_heads_previewed``),
    and ``person``'s preview at it passed since, saying nothing would change.
    A head since moves only an app's pin, which nothing HQ runs reads: it
    waits for no adoption and is previewed by nobody."""

    with numbered(_HEADS):
        _heads_previewed(person, HOST_PREVIEW_FAILED)
        _asked(
            operation_registry()[HOST_APPLY],
            MACHINE,
            person,
            timedelta(hours=1),
            _reported(HOST_IN_SYNC),
            approver=person,
            parameters={"revision": NEWEST_HEAD},
            check=True,
        )
        _head_read(PINNED_HEAD, "Pin the relay to 1.9.1 (#43)")
        pinned = _host_catalog(PINNED_HEAD, **_SETUP, **{RELEASED: "pinned"})
        scan = _scanned("example-scan-pinned", pinned, "Read the playbooks.", timedelta(minutes=30))
    if _previews().filter(state=OperationRequest.State.QUEUED).exists() or judged(scan.result["proposal"]).changes:
        raise RuntimeError("A head that moves only a released app's pin was previewed, or waits to be adopted.")


def head_preview_failed(person: Principal) -> None:
    """HQ's own preview failed at the newest head (``_heads_previewed``), and nobody ran another."""

    with numbered(_HEADS):
        _heads_previewed(person, HOST_PREVIEW_FAILED)


def head_previewing(person: Principal) -> None:
    """HQ's preview of a head that landed two minutes ago is running, the one before it with nothing left to apply."""

    with numbered(_HEADS):
        _heads_previewed(person, HOST_IN_SYNC)
        _head_read(PINNED_HEAD, "Keep the journal for 90 days (#43)")
        found = _host_catalog(PINNED_HEAD, **{SETUP_ROLE: "changed again"})
        scan = _scanned("example-scan-previewing", found, "Read the playbooks.", timedelta(minutes=2))
        run = _previews().get(state=OperationRequest.State.QUEUED)
        OperationRequest.objects.filter(pk=run.pk).update(created_at=scan.created_at, updated_at=scan.created_at)
        _carry_out(run, scan.created_at, _working(((HOST_TASK, "started", ""),)))


# How the head of each of ``head_held`` landed, by what holds it.
HELD: Mapping[str, Mapping[str, Any]] = {
    # HQ's GitHub App merged it, with nobody's decision in HQ behind it.
    "": {"by": APP_ACCOUNT},
    "-unknown": {"by": ("1000002", "example-stranger")},
    "-pushed": {"how": "push"},
    # GitHub refused the list of who moved the branch.
    "-unread": {},
}


def head_held(person: Principal, by: str = "") -> None:
    """A head that landed two minutes ago as ``HELD`` says of ``by``: no
    preview of it runs until ``person`` asks for one."""

    with numbered(_HELD_HEAD):
        _heads_previewed(person, HOST_IN_SYNC)
        _head_read(PINNED_HEAD, "Keep the journal for 90 days (#43)", **HELD[by])
        if by == "-unread":
            amend(REPOSITORY_KIND, change={"moves": None}, repository=SOURCE_REPOSITORY)
        found = _host_catalog(PINNED_HEAD, **{SETUP_ROLE: "changed again"})
        _scanned("example-scan-held", found, "Read the playbooks.", timedelta(minutes=2))
    if _previews().filter(state=OperationRequest.State.QUEUED).exists():
        raise RuntimeError("A head no person merged was previewed.")


def _previews() -> QuerySet[OperationRequest]:
    return OperationRequest.objects.filter(resource__key=resource_key(HOST_APPLY), input__check=True)


def head_change_waits(person: Principal) -> None:
    """The newest head changes the machines, their apps and HQ's own
    playbooks, and HQ's preview of it passed (``_heads_previewed``): one
    approval of ``person`` for all three."""

    with numbered(_STALE):
        _heads_previewed(person, HOST_CHANGES, releases=True, adopts=True)


def head_changes_sites(person: Principal, *, lands: bool) -> None:
    """The newest head changes the machines, their apps and the Caddyfile of
    both, which the playbooks' repository holds (``site_steps.with_setup``);
    given ``lands``, one HQ has yet to preview is there since."""

    with numbered(_STALE):
        _heads_previewed(person, HOST_CHANGES, releases=True)
        if lands:
            _head_read(PINNED_HEAD, "Keep the journal for 90 days (#43)")


def head_releases(person: Principal) -> None:
    """The newest preview applied by ``person``, and the release after it runs."""

    run = _applied_from(_previews().latest("created_at"), person)
    _carry_out(run, run.created_at, _reported(HOST_APPLIED))
    release = OperationRequest.objects.get(instance=run.instance, resource__key=resource_key(APPS_APPLY))
    # Asked before the loads that follow it, which the estate's clock dates alike.
    at = release.created_at - timedelta(seconds=1)
    OperationRequest.objects.filter(pk=release.pk).update(created_at=at, updated_at=at)
    _carry_out(release, at, _working(((PULL_TASK, "started", f"{CHANGED_APPS[0]}: pull (1 of 2)"),)))


def head_varies(person: Principal) -> None:
    """The newest head changes the machines, their apps and a variables file
    every playbook reads, and HQ's preview of it passed."""

    with numbered(_STALE):
        _heads_previewed(person, HOST_CHANGES, releases=True, varies=True)


def head_rejected(person: Principal) -> None:
    """That preview (``head_change_waits``) turned down by ``person``, who said why."""

    head_change_waits(person)
    reject_preview(person, "Restarts the resolver before its standby is up.")


def reject_preview(person: Principal, reason: str) -> None:
    """HQ's newest preview turned down by ``person``, for ``reason``."""

    asked = {"operation_id": str(_previews().latest("created_at").pk), "reason": reason}
    with numbered(_REJECTED_HEAD), doors.request(f"/commands/{REJECT_PREVIEW}/"):
        _ran(REJECT_PREVIEW, asked, principal=person, key="example-reject-head")


def head_adoption_waits(person: Principal) -> None:
    """The newest head changes HQ's own playbooks and nothing on the
    machines, so its adoption alone waits for ``person``."""

    with numbered(_STALE):
        _heads_previewed(person, HOST_IN_SYNC, adopts=True)


def head_previewed_then_adopted(person: Principal) -> None:
    """HQ's preview of a head that changes its playbook passed, and ``person``
    adopted that change on its own: HQ previewed the head again at the
    playbook as adopted now, and that preview passed with changes."""

    with numbered(_STALE):
        _heads_previewed(person, HOST_CHANGES, adopts=True)
        scan = SourceProposal.objects.latest("pk").operation
        _adopt(scan, person)
        adopted_at = scan.created_at + timedelta(hours=1)
        run = _previews().get(state=OperationRequest.State.QUEUED)
        OperationRequest.objects.filter(pk=run.pk).update(created_at=adopted_at, updated_at=adopted_at)
        _carry_out(run, adopted_at, _reported(HOST_CHANGES))


def date_instances() -> None:
    """Each workflow instance opened and ended when its work says, which a set dates after HQ filed it."""

    # One done ends again as its steps say, once they are dated too, as does
    # one whose later steps are another's runs: each that its name says and its
    # records tell of now. One another took the place of keeps the steps it ended with.
    workflows, newest = {each.name: each for each in declared()}, {row.name: row for row in rows()}
    with projection_scope():
        again = [
            row.pk
            for row in newest.values()
            if row.ended_as == WorkflowEnd.DONE or (row.ended_at and workflows[row.workflow].beside)
            if workflows[row.workflow].being(row) is not None
        ]
    WorkflowInstance.objects.filter(pk__in=again).update(ended_at=None, ended_as=None, steps=[])
    for row in rows():
        opened = min(each.created_at for each in (*row.runs, *row.requests))
        ended = row.ended_at and work_ended(row, ())
        WorkflowInstance.objects.filter(pk=row.pk).update(opened_at=opened, ended_at=ended)
    close_ended()


def approved_held(owner, ended: str) -> None:
    """The package upgrade on the edge machine that ``owner``'s assistant
    asked for them once the runs there ended, waiting for ``owner`` while
    ``ended`` is "asked", else approved by them and under way while it is
    "running", failed while "failed", else done ("done-earlier": twenty minutes
    ago): an approval whose work its entry and its card follow, by a person
    approving their own agent's ask."""

    person = web_principal(owner)
    # A set planted beside another, rolled back, reads the estate's own adoption again.
    upgrade = operation_registry(catch_up())[PACKAGE_UPGRADE]
    _freed(EDGE)
    upgrading = (*UPGRADED.events[:1], ("Upgrade the security packages", "started", ""))
    carried_out = _reported(UPGRADE_FAILED if ended == "failed" else UPGRADED)
    if ended == "running":
        carried_out = _working(upgrading)
    agent = signed_in(assistant_claims(), MCP_INTERFACE)
    approver = None if ended == "asked" else person
    with numbered(_APPROVED):
        _asked(upgrade, EDGE, agent, timedelta(minutes=2), carried_out, approver=approver)
    if ended == "done-earlier":
        ran = OperationRequest.objects.filter(approval__isnull=False).latest("created_at")
        ago = timedelta(minutes=20)
        OperationRequest.objects.filter(pk=ran.pk).update(
            created_at=F("created_at") - ago, claimed_at=F("claimed_at") - ago, completed_at=F("completed_at") - ago
        )


def asks_to_approve(update: dict[str, Any], repository: str) -> None:
    """The agent asks to approve ``update``, open in ``repository``, which
    waits for a person whatever its rules."""

    agent = token_principal(CLAIMS, MCP_INTERFACE)
    asked = {"repository": repository, "number": update["number"], "head_sha": update["head"]}
    with doors.mcp():
        observe(agent)
        doors.held(run_capability(APPROVE_UPDATE, asked, principal=agent, idempotency_key="example-approve-update"))


def proposed() -> None:
    """The commits after the one adopted, each scanned as the branch moved:
    one whose procedures HQ cannot adopt, then the newest, which widens what
    a run may do and waits for a person to adopt or reject it; and a scan
    that failed after them."""

    _scanned(
        "example-scan-unready",
        catalog(UNREADY, UNREADY_REVISION, unpinned=UNREADY_PLUGINS),
        "Read the playbooks.",
        timedelta(days=1),
    )
    _scanned("example-scan-widened", catalog(WIDENED, WIDENED_REVISION), "Read the playbooks.", timedelta(hours=3))
    _scanned("example-scan-failed", MISSING, "HQ couldn't reach your repository's host.", timedelta(minutes=25))


def fixed_from_finding(owner) -> None:
    """The newest commit adopted by ``owner``, and its disk cleanup run from
    the finding that a disk of the machine is nearly full; HQ's next look
    still finds it (``finding_flow``)."""

    person = web_principal(owner)
    proposed()
    _adopt_widened(person)
    # Pressed from the finding's row, whose link names it.
    found = f"finding_run:finding:filesystem-nearly-full:machine:{MACHINE}"
    cleanup = operation_registry()["homelab.disk_cleanup"]
    with numbered(_FIXES):
        _asked(cleanup, MACHINE, person, timedelta(hours=1), _reported(DONE), approver=person, instance=found)


def asked_from_finding(owner) -> None:
    """The playbook that restarts a machine adopted by ``owner`` (``restarts``),
    and the agent's restart asked from the finding that the machine waits on
    one, which waits for a person."""

    restarts(web_principal(owner))
    _freed(MACHINE)
    agent = token_principal(CLAIMS, MCP_INTERFACE)
    with doors.mcp():
        observe(agent)
    restart = operation_registry()[_RESTART["declaration"]["id"]]
    ruled(owner, capability_name(restart.id), CapabilityRule.Rule.APPROVE)
    # Asked with no link, it is filed under the one finding that offers that run.
    _asked(restart, MACHINE, agent, timedelta(minutes=5), _reported(DONE), approver=None)


def moved_since_asked(owner) -> None:
    """The agent's runs of the cache flush and the package upgrade held for
    ``owner``, then the newest commit adopted, which escalates the flush and
    retires the upgrade: neither measures as it was asked."""

    agent = token_principal(CLAIMS, MCP_INTERFACE)
    proposed()
    for operation in (PACKAGE_UPGRADE, CACHE_FLUSH):
        _held(operation_registry()[operation], MACHINE, agent, owner)
    _adopt_widened(web_principal(owner))


def _adopt_widened(person: Principal) -> None:
    """The newest commit, which waits for a person, adopted by ``person``."""

    proposal = SourceProposal.objects.get(revision=WIDENED_REVISION)
    pressed(ADOPT, {"proposal": proposal.pk}, person=person, key="example-adopt-widened")
    catch_up()


def health_unread_until_adopted(person: Principal) -> None:
    """Host health stated by no playbook adopted now: the commit after the
    estate's, whose sidecars name no such reading, adopted by ``person``, and
    the commit after that, which names it again, scanned and waiting."""

    procedures = tuple(SourceProposal.objects.get(adoptions=AdoptedCatalog.objects.latest("pk")).procedures)
    unread = tuple(
        _moved(each, declared={"readings": [kind for kind in readings if kind != HEALTH_KIND]})
        if (readings := each["declaration"].get("readings"))
        else each
        for each in procedures
    )
    revision = _commit("State no host health.")
    _adopt(
        _scanned("example-scan-health-unread", catalog(unread, revision), "Read the playbooks.", timedelta(hours=2)),
        person,
    )
    _scanned(
        "example-scan-health-read", catalog(procedures, _commit("State host health again.")), "Read the playbooks."
    )


def read_changed(person: Principal) -> None:
    """A commit after the estate's that changes how a mount's use is read,
    adopted by ``person`` once the runs on each server ended, so the read is
    asked again on every machine it reaches."""

    for machine in machine_catalog():
        if machine.is_server:
            _freed(machine.name)
    moved = {DISK_ROLE: hexed("playbooks", DISK_ROLE, "read again", length=40)}
    found = catalog(revision=_commit("Read a mount's use another way."), moved=moved)
    _adopt(_scanned("example-scan-read-changed", found, "Read the playbooks.", timedelta(hours=1)), person)


def unadoptable() -> None:
    """A scan after the estate's that read the commit HQ can't adopt again,
    so it is the one that waits."""

    _scanned(
        "example-scan-unadoptable", catalog(UNREADY, UNREADY_REVISION, unpinned=UNREADY_PLUGINS), "Read the playbooks."
    )


def partly_adoptable() -> None:
    """A scan after the estate's that read a commit HQ can adopt all but one
    playbook of, so that one waits beside the rest."""

    _scanned("example-scan-partly", catalog(PARTLY, PARTLY_REVISION), "Read the playbooks.")


def unattended() -> None:
    """HQ's playbook workers last arrived three hours ago, longer than their
    timer lets pass, and its run's lease ran out then: the run that waits
    reads as not started, and no scan is asked and each run is refused."""

    then = timezone.now() - timedelta(hours=3)
    for profile in PROFILES:
        UpstreamReading.objects.update_or_create(
            key=automation_heartbeat(profile), defaults={"value": {}, "observed_at": then}
        )
    work = OperationRequest.objects.filter(action__in=AUTOMATION_WORK, claimed_at__gt=then)
    OperationLease.objects.filter(operation__in=work).update(expires_at=then)
    work.update(claimed_at=then)


# The id the agent's runs are found by, as an investigation's would be.
CORRELATION = "incident-7"
# How long the working run's worker holds it from the moment the estate is
# built: as long as anyone browses it, so the run reads as working throughout.
WORKING_LEASE = timedelta(hours=8)


# Each task, its outcome and what it said, then its warnings where it warned.
type Events = tuple[tuple[str, str, str] | tuple[str, str, str, tuple[str, ...]], ...]


@dataclass(frozen=True, slots=True)
class Ended:
    """How a past run ended, as its worker reported it: its ending, which
    names its first task to fail as the worker does, and the result its
    playbook stated."""

    ending: Ending
    message: str = ""
    events: Events = ()
    # The machine each task that was delegated acted on, by the task.
    delegated: Mapping[str, str] = frozendict()
    # The readings its playbook stated on its machine, by kind (``RunStated``).
    readings: dict[str, list[dict[str, Any]]] | None = None
    # What its playbook wrote of what it changes on its machine (``RunPreview``).
    preview: str = ""
    # What its worker's report left out (``run_outcome.LEFT_OUT``).
    left_out: str = ""


def _events(host: str, events: Events, delegated: Mapping[str, str] = frozendict()) -> list[RunEvent]:
    found = []
    for task, outcome, said, *warned in events:
        event = RunEvent(
            host=delegated.get(task, host),
            task=task,
            outcome=TaskOutcome(outcome),
            message=said,
            warnings=[line for lines in warned for line in lines],
            data="",
        )
        if task in delegated:
            event["ran_for"] = host
        found.append(event)
    return found


# How the server's past runs ended, as their worker reported it: a playbook
# that states no result reports none.
DONE = Ended(
    Ending.SUCCEEDED,
    events=(
        ("Read what the cache holds", "ok", ""),
        ("Empty the cache", "changed", "Emptied."),
        ("Check the cache is empty", "ok", ""),
    ),
)
# A preview of it on the server, whose read warned that it could not examine
# two paths, and which wrote what it would change.
PREVIEWED = Ended(
    Ending.SUCCEEDED,
    events=(
        (
            "Read what the cache holds",
            "ok",
            "Not all paths examined, check warnings for details",
            (
                "Skipped '/srv/example/cache' path due to this access issue: '/srv/example/cache' is not a directory",
                "Skipped '/srv/example/spool' path due to this access issue: '/srv/example/spool' is not a directory",
            ),
        ),
        ("Empty the cache", "changed", ""),
        ("Check the cache is empty", "skipped", ""),
    ),
    preview=PREVIEW,
)
FAILED = Ended(
    Ending.TASK_FAILED,
    events=(("Read what the cache holds", "ok", ""), ("Empty the cache", "failed", "The service did not answer.")),
)
# One whose machine could not be reached, one that refused its login's key,
# and one cancelled in HQ while it ran.
UNREACHABLE = Ended(
    Ending.UNREACHABLE,
    events=(
        ("Read what the cache holds", "unreachable", "Failed to connect to the host via ssh: Connection timed out"),
    ),
)
KEY_REFUSED = Ended(
    Ending.KEY_REFUSED,
    message="cache-admin",
    events=(
        (
            "Read what the cache holds",
            "refused",
            "Task failed: Failed to connect to the host via ssh: cache-admin@192.0.2.20: Permission denied (publickey).",
        ),
    ),
)
CANCELLED = Ended(
    Ending.CANCELLED,
    events=(("Read what the cache holds", "ok", ""), ("Empty the cache", "changed", "Emptied.")),
)
# How far the working run has got: two tasks done, the third under way.
UNDER_WAY = (
    ("Read what the cache holds", "ok", ""),
    ("Empty the cache", "changed", "Emptied."),
    ("Check the cache is empty", "started", ""),
)
# How the read ended on the machine it last ran on: the result its playbook stated.
REPORTED = Ended(
    Ending.SUCCEEDED,
    message="/: 120.5 GB of 460.4 GB used (27%)",
    events=(("Read the mount's use", "ok", ""),),
    readings={
        "host.filesystem": [
            {"mount": "/", "free_bytes": 365226196992, "total_bytes": 494345830400, "read_at": "2026-11-13T12:00:00Z"}
        ]
    },
)

# How it ended where it stated its machine's health, and no result of its own.
FOUND_HEALTHY = Ended(
    Ending.SUCCEEDED,
    events=(("Read the mount's use", "ok", ""), ("Read the failed units", "ok", "")),
    readings={HEALTH_KIND: [HEALTHY]},
)


# What the applier stated of each service it released (its ``compose_project_outcomes``),
# one the commit did not change left as it ran, and of the pull, which applied it.
RELEASES = [
    {"project": app, "service": service, "image": image, "running_digest": f"sha256:{hexed('digest', service)}", **said}
    for app, service, image, said in (
        (
            "forgejo",
            "forgejo",
            "codeberg.org/forgejo/forgejo:9.0.1",
            {"health": "healthy", "result": "ok", "changed": True},
        ),
        (
            "immich",
            "immich",
            "ghcr.io/immich-app/immich-server:v1.120.0",
            {"health": "healthy", "result": "ok", "changed": True},
        ),
        (
            "immich",
            "machine-learning",
            "ghcr.io/immich-app/immich-machine-learning:v1.120.0",
            {"health": "healthy", "result": "ok", "changed": False},
        ),
        ("jellyfin", "jellyfin", "jellyfin/jellyfin:10.10.0", {"health": "healthy", "result": "ok", "changed": False}),
        # A pull names every app its machine releases, so each other app is left as it ran.
        *(
            (app, app, image, {"health": "healthy", "result": "ok", "changed": False})
            for app, _port, image in CONTAINERS
            if app not in {"forgejo", "immich", "jellyfin", "hq"}
        ),
    )
]


def _receipt(revision: str, pulled: Iterable[dict[str, Any]], *, unit: str = "success") -> dict[str, Any]:
    """The machine's pull of ``revision``, its unit ended as ``unit``, as the
    applier states it of what it ``pulled``: every app the machine releases."""

    pulled = tuple(pulled)
    return {
        "revision": revision,
        "last_attempt": revision,
        "ok": all(each["result"] == "ok" for each in pulled),
        "unit_result": unit,
        "releases": sorted({each["project"] for each in pulled}),
    }


APPLIED = Ended(
    Ending.SUCCEEDED,
    events=(
        ("Fetch the commit", "ok", ""),
        ("Release forgejo", "changed", "Released."),
        ("Release immich", "changed", "Released."),
        ("Release jellyfin", "ok", "Unchanged."),
    ),
    readings={
        "apps.pull": RELEASES,
        "apps.receipt": [_receipt(APPLY_REVISION, RELEASES)],
    },
)
UPGRADED = Ended(
    Ending.SUCCEEDED,
    events=(
        ("Refresh the package index", "ok", ""),
        ("Upgrade the security packages", "changed", "Upgraded 3 packages."),
        ("Check no upgrade asked for is left", "ok", ""),
    ),
)
# The upgrade stopped by a package its mirror no longer serves.
UPGRADE_FAILED = Ended(
    Ending.TASK_FAILED,
    events=(
        ("Refresh the package index", "ok", ""),
        ("Upgrade the security packages", "failed", "The mirror did not serve openssl."),
    ),
)
# How a run of each procedure ends when nothing goes wrong: what ``finished`` reports.


def _came_back(uptime: timedelta) -> Ended:
    """A check of a machine that started ``uptime`` ago, with nothing failed."""

    boot = {"system_state": "running", "came_back": True, "units_failed": [], "oom_kills": 0}
    return Ended(Ending.SUCCEEDED, readings={"host.boot": [{**boot, "uptime_seconds": int(uptime.total_seconds())}]})


ENDS_WELL = {
    CACHE_FLUSH: DONE,
    DISK_REPORT: REPORTED,
    PACKAGE_UPGRADE: UPGRADED,
    APPS_APPLY: APPLIED,
    "homelab.reboot_verify": _came_back(timedelta(days=40)),
}
HOST_TASK = "Start the host unit for the revision and wait for it to end"
# An apply of the host playbook whose unit failed on the server.
HOST_FAILED = Ended(
    Ending.TASK_FAILED,
    events=((HOST_TASK, "failed", "The unit ended with exit code 2."),),
)
# HQ's preview of the host playbook, stopped as it read the recap, and one that says nothing would change.
HOST_PREVIEW_FAILED = Ended(
    Ending.TASK_FAILED,
    events=(
        (HOST_TASK, "ok", ""),
        ("State what host.yml said for HQ", "failed", "The recap could not be read."),
    ),
)
HOST_IN_SYNC = Ended(
    Ending.SUCCEEDED,
    events=(
        (HOST_TASK, "ok", ""),
        ("State what host.yml said for HQ", "ok", ""),
    ),
    # Run on the server, it sets up the edge machine too.
    readings={
        "host.recap": [
            {"host": host, "ok": 40, "changed": 0, "unreachable": 0, "failed": 0}
            for host in (MACHINE, EDGE, "localhost")
        ]
    },
)
# What the host playbook names as what changes on the machine (``host_recap.NamedChange``).
HOST_NAMED = [
    {
        "change": "added",
        "name": "example-metrics",
        "said": "The dashboards read the machine's own metrics. "
        "Now: monitoring (192.0.2.0/28) to node-exporter (198.51.100.7), TCP 9100.",
    },
    {
        "change": "changed",
        "name": "example-relay-edge",
        "said": "The relay to the edge machine, port 9001: from its network, where it was one address",
    },
    {"change": "removed", "name": "example-legacy", "said": "Port 8088 no longer opens to anyone"},
]
# HQ's preview of the host playbook at a head that changes the machine.
HOST_CHANGES = Ended(
    Ending.SUCCEEDED,
    events=HOST_IN_SYNC.events,
    preview=PREVIEW,
    readings={
        "host.recap": [
            {"host": MACHINE, "ok": 37, "changed": 3, "unreachable": 0, "failed": 0, "changes": HOST_NAMED},
        ]
    },
)
# The same of a head that changes the edge machine too, from the server its playbook runs on.
BOTH_CHANGE = replace(
    HOST_CHANGES,
    readings={
        "host.recap": [
            *(HOST_CHANGES.readings or {})["host.recap"],
            {"host": EDGE, "ok": 21, "changed": 1, "unreachable": 0, "failed": 0},
        ]
    },
)
# The apply of that head, which states what it changed as its preview did, and the parts alone it played.
HOST_APPLIED = replace(
    HOST_CHANGES,
    events=((HOST_TASK, "changed", ""),),
    readings={
        "host.recap": [
            {**each, "plays": ["Firewall", "Logs", "Metrics", "Reverse proxy"]}
            for each in (HOST_CHANGES.readings or {})["host.recap"]
        ]
    },
)
# HQ's preview of the host playbook that passed, what it stated past the bridge's bounds.
HOST_UNTOLD = Ended(
    Ending.SUCCEEDED,
    events=HOST_IN_SYNC.events,
    preview=PREVIEW,
    left_out="1 part of what the playbook stated is not reported: 1 past the bridge's bounds.",
)


def procedures() -> list[AdoptedProcedure]:
    """The ``homelab.*`` procedures adopted, each one a seed can ask for with no inputs, by id."""

    return [
        manifest
        for operation_id, manifest in sorted(operation_registry().items())
        if operation_id.split(".")[0] == "homelab" and asks_nothing(manifest)
    ]


def askers(owner) -> tuple[Principal, Principal, Principal | None]:
    """Who asks for the estate's runs, ``owner`` and the agent, and who
    approves an agent's held ask: only a person, never the shell."""

    owner = owner or get_user_model().objects.order_by("pk").first()
    agent = token_principal(CLAIMS, MCP_INTERFACE)
    if owner is None:
        return cli_principal(), agent, None
    person = web_principal(owner)
    return person, agent, person


# The weeks behind the estate: what ran, where, how many days ago and how it
# ended, asked by the agent where it says so. The server's packages failed to
# upgrade once, and did the next day.
_WEEKS = (
    (PACKAGE_UPGRADE, MACHINE, 33, UPGRADED, False),
    (PACKAGE_UPGRADE, EDGE, 32, UPGRADED, False),
    (CACHE_FLUSH, MACHINE, 29, DONE, True),
    (PACKAGE_UPGRADE, MACHINE, 26, UPGRADED, False),
    (PACKAGE_UPGRADE, EDGE, 25, UPGRADED, False),
    (DISK_REPORT, EDGE, 22, FOUND_HEALTHY, True),
    (PACKAGE_UPGRADE, MACHINE, 19, UPGRADE_FAILED, False),
    (PACKAGE_UPGRADE, MACHINE, 18, UPGRADED, False),
    (PACKAGE_UPGRADE, EDGE, 17, UPGRADED, False),
    (CACHE_FLUSH, MACHINE, 14, DONE, True),
    (PACKAGE_UPGRADE, MACHINE, 12, UPGRADED, False),
    (PACKAGE_UPGRADE, EDGE, 11, UPGRADED, False),
    (CACHE_FLUSH, MACHINE, 8, DONE, False),
    (PACKAGE_UPGRADE, MACHINE, 5, UPGRADED, False),
    (PACKAGE_UPGRADE, EDGE, 4, UPGRADED, False),
    (DISK_REPORT, EDGE, 1, REPORTED, True),
)


def runs(owner=None) -> None:
    """The example procedures adopted, their logins tried, and the weeks of
    runs behind them (``_WEEKS``), every one ended."""

    person, agent, approver = askers(owner)
    agent = placed(agent, MACHINE)
    adopted(person)
    logins()
    registry = operation_registry()
    for operation, host, days, ended, by_agent in _WEEKS:
        asker = agent if by_agent else person
        _asked(registry[operation], host, asker, timedelta(days=days), _reported(ended), approver=approver)


def unsettled(owner=None, *, server: str = MACHINE, read_on: str = EDGE, waiting_on: str = EDGE, past: int = 9) -> None:
    """The commits after the one adopted (``proposed``), ``past`` runs of the
    first procedure on ``server`` ending each way in turn, a finished run of
    the second on ``read_on``, and one run held, one working and one waiting now.

    Every other machine and the second procedure, a read, stay free to run.
    """

    person, agent, approver = askers(owner)
    proposed()
    supplied = procedures()
    first, *others = supplied
    endings: tuple[tuple[Principal, Callable[[OperationRequest], None], str], ...] = (
        (person, _reported(DONE), ""),
        (person, _reported(FAILED), ""),
        (agent, _reported(DONE), ""),
        (agent, _reported(DONE), CORRELATION),
        (person, _called_off(person), ""),
        (person, _outlived, ""),
        (person, _reported(UNREACHABLE), ""),
        (person, _reported(KEY_REFUSED), ""),
        (agent, _reported(CANCELLED), ""),
    )
    for index in range(past):
        asker, carried_out, correlation = endings[index % len(endings)]
        ago = timedelta(days=2 + 3 * (past - 1 - index), hours=2)
        _asked(first, server, asker, ago, carried_out, approver=approver, correlation=correlation)
    _asked(first, server, person, timedelta(days=1), _reported(PREVIEWED), approver=approver, check=True)
    if others:
        _asked(others[0], read_on, person, timedelta(hours=5), _reported(REPORTED), approver=approver)
    # An agent's ask, held before the runs below began, so its card waits for the one on its machine.
    changes = [manifest for manifest in supplied if manifest.effect.changes]
    if changes:
        _held(changes[-1], server, agent, owner)
    # Now: one run working on the server, one waiting. Both are the operator's
    # own: a run an agent asked for and a person approved stands on its card
    # until its outcome has been shown, which a saved copy never ends.
    working(owner, server)
    if len(others) > 1:
        waiting(owner, waiting_on)


def working(owner=None, host: str = MACHINE) -> None:
    """The first procedure ``owner`` asked for on ``host`` three minutes ago, its worker at it."""

    person, _agent, approver = askers(owner)
    _asked(procedures()[0], host, person, timedelta(minutes=3), _working(UNDER_WAY), approver=approver)


def waiting(owner, host: str = EDGE) -> None:
    """A package upgrade ``owner`` asked for on ``host`` a minute ago, which no worker has taken."""

    person, _agent, approver = askers(owner)
    upgrade = operation_registry()[PACKAGE_UPGRADE]
    _asked(upgrade, host, person, timedelta(minutes=1), lambda _run: None, approver=approver)


def _held(manifest, host, agent, owner) -> None:
    """The operator asks to see the agent's runs of ``manifest`` first, so
    the one it asks for on ``host`` waits for a person."""

    name = capability_name(manifest.id)
    # An agent has connected before anyone can set its rules.
    with doors.mcp():
        observe(agent)
    ruled(owner, name, CapabilityRule.Rule.APPROVE)
    key = f"example-held-run-{manifest.id}"
    with doors.mcp():
        doors.held(run_capability(name, {"hosts": [host]}, principal=agent, idempotency_key=key))


def _asked(
    manifest,
    host,
    principal,
    ago,
    carried_out,
    *,
    approver: Principal | None,
    correlation="",
    instance: str | None = None,
    parameters=None,
    check=False,
) -> None:
    """One run of ``manifest`` on ``host`` (its preview where ``check``), asked for ``ago``, approved by
    ``approver`` where the ask waits for a person (left waiting without
    one), then carried out, each audit row it writes dated to the moment
    its step happened: the ask, the decision, the claim and the end."""

    at = back(ago, manifest.id, host)
    name = capability_name(manifest.id)
    # Each ask through its asker's own door, as the command page or the MCP server binds one.
    door = doors.mcp() if principal.interface == MCP_INTERFACE else doors.request(f"/commands/{name}/")
    key = f"example-run-{manifest.id}-{host}-{int(ago.total_seconds())}"
    with stamped(lambda *_: {"created_at": at}), door:
        asked = {
            "hosts": [host],
            "correlation": correlation,
            **({"parameters": parameters} if parameters else {}),
            **({"check": True} if check else {}),
        }
        answer = _ran(name, asked, principal=principal, key=key, instance=instance)
    queued = at
    if is_held(answer):
        if approver is None:
            # Nobody here may approve it, so it waits, as a real one would.
            return
        held = answer["approval"]["id"]
        queued = at + timedelta(seconds=5) + share(timedelta(seconds=40), key, "decided")
        # The decision's own time is the clock's when it is written, and its row says it.
        with (
            stamped(lambda *_: {"created_at": queued}),
            frozen(queued),
            doors.page("approvals:request", approval_id=held),
        ):
            answer = _ran(APPROVE, {"approval_id": held}, principal=approver, key=f"{key}-approved")["result"]
        ApprovalRequest.objects.filter(pk=held).update(created_at=at)
    run = OperationRequest.objects.get(pk=answer["operation"]["id"])
    OperationRequest.objects.filter(pk=run.pk).update(created_at=queued, updated_at=queued)
    _carry_out(run, queued, carried_out)


def _carry_out(run: OperationRequest, queued: datetime, carried_out: Callable[[OperationRequest], None]) -> None:
    """``carried_out`` done to ``run``, each audit row it writes and the run's
    own times dated as long after ``queued`` as a worker would take, and what
    its end asked for read since."""

    claimed, completed = _times(run.pk, queued)

    def when(obj, *_: Any) -> dict[str, Any]:
        return {"created_at": completed if getattr(obj, "completed_at", None) else claimed}

    with stamped(when):
        carried_out(run)
    answered()
    _dated(run.pk, queued)


def finished(run: OperationRequest, ended: Ended | None = None) -> None:
    """``run`` claimed, if no worker holds it yet, and reported as ``ended``,
    or as its procedure ends well (``ENDS_WELL``)."""

    _reported(ended or ENDS_WELL[run.input["operation"]])(run)


def started(run: OperationRequest, events: Events) -> None:
    """``run`` claimed, its worker holding it through ``events`` so far."""

    _working(events)(run)
    run.refresh_from_db()


# The task that pulls, delegated to the machine that plays the server's pull.
PULL_TASK = "Start the pull unit and wait for it to end"


def released(app: str, revision: str, image: str = "", *, unit: str = "success", failed: str = "") -> Ended:
    """The applier's pull of ``revision`` that released ``app`` alone, on
    ``image`` where a registry publishes it, each other app left as it ran,
    its unit ended as ``unit``; one whose app ``failed`` did not start failed
    for that app, and its run with it."""

    moved: dict[str, Any] = {"changed": True, **({"image": image} if image else {})}
    fell: dict[str, Any] = {
        "result": "failed",
        "health": "failed: exited with code 1",
        "image": "",
        "running_digest": "",
    }
    pulled = [
        {**each, "changed": False, **{app: moved, failed: fell}.get(str(each["project"]), {})} for each in RELEASES
    ]
    unproven = (("Require the pull to have proven every app", "failed", f"{failed}: exited with code 1"),)
    return Ended(
        Ending.TASK_FAILED if failed else Ending.SUCCEEDED,
        events=(
            (PULL_TASK, "changed", ""),
            (f"Release {app}", "changed", "Released."),
            *(unproven if failed else ()),
        ),
        delegated={PULL_TASK: EDGE},
        readings={"apps.pull": pulled, "apps.receipt": [_receipt(revision, pulled, unit=unit)]},
    )


def released_before(person: Principal, app: str, revision: str) -> None:
    """The applier's run that released ``app`` at ``revision``, asked by ``person`` nine days ago."""

    applier, asked = operation_registry()[APPS_APPLY], {"revision": revision}
    ended = _reported(released(app, revision))
    _asked(applier, MACHINE, person, timedelta(days=9), ended, approver=person, parameters=asked)


def pressed(name: str, payload: dict[str, Any], *, person: Principal, key: str) -> dict[str, Any]:
    """What ``person`` pressing ``name`` on its page answers (``_ran``)."""

    with doors.page("command", name=name):
        return _ran(name, payload, principal=person, key=key)


def _ran(
    name: str,
    payload: dict[str, Any],
    *,
    principal: Principal,
    key: str | None,
    target: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    """What ``principal`` pressing ``name`` answers, through the runner as its
    page asks it, pressed for the workflow ``instance`` where its link names
    one; the estate stops where a step it builds on is refused."""

    return doors.done(
        run_capability(name, payload, principal=principal, target=target, idempotency_key=key, instance=instance)
    )


@contextmanager
def numbered(namespace: UUID = _RUNS) -> Iterator[None]:
    """Draw each UUID a record made in the block takes by default, every
    model's, from its field and its place among that field's, so every build
    of the estate gives a record the same address: a page one build found
    (dev:look's walk, each of its shares, a base) is the page another build
    answers. The default is swapped while the block lasts, so an id read
    before its row is saved, or written by ``bulk_create``, is the drawn one
    too; an inner block draws its own until it ends."""

    fields = [
        (field, field.default)
        for model in apps.get_models()
        for field in model._meta.concrete_fields
        if isinstance(field, UUIDField) and callable(field.default)
    ]
    try:
        for field, _ in fields:
            _defaults_to(field, _drawn(namespace, f"{field.model._meta.label}.{field.name}"))
        yield
    finally:
        for field, default in fields:
            _defaults_to(field, default)


def _drawn(namespace: UUID, field: str) -> Callable[[], UUID]:
    written = count()
    return lambda: uuid5(namespace, f"{field}:{next(written)}")


def _defaults_to(field: UUIDField, default: Callable[[], UUID]) -> None:
    field.default = default
    # Django caches the function a field draws its default from (``Field._get_default``).
    vars(field).pop("_get_default", None)


def _claimed(run: OperationRequest) -> None:
    """Its worker's claim, of its own profile's runs, unless one holds it already."""

    if run.state == OperationRequest.State.CLAIMED:
        return
    with doors.controller("claim"), doors.committed():
        claimed = claim_next_operation(
            WORKER, capabilities=CLAIMS_RUNS, attempt=f"claim-{run.pk.hex[:12]}", profile=run_profile(run)
        )["operation"]
    if claimed is None or claimed["id"] != str(run.pk):
        raise RuntimeError("The estate's run was not the one its worker claimed.")


def _reported(ended: Ended) -> Callable[[OperationRequest], None]:
    def carry_out(run: OperationRequest) -> None:
        _claimed(run)
        host = run.input["hosts"][0]
        with doors.controller("renew"):
            renew_operation(str(run.pk), controller_id=WORKER, events=_events(host, ended.events, ended.delegated))
        failed = next((task for task, outcome, *_ in ended.events if outcome == "failed"), "")
        report = ControllerReport(
            success=ended.ending == Ending.SUCCEEDED,
            observed_generation=run.input["generation"],
            outcome=ended_as(
                ended.ending,
                task=failed if ended.ending == Ending.TASK_FAILED else "",
                host=host if ended.ending in (Ending.TASK_FAILED, Ending.UNREACHABLE, Ending.KEY_REFUSED) else "",
                message=ended.message,
            ),
            stated={"readings": {host: ended.readings}} if ended.readings else MISSING,
            preview={host: ended.preview} if ended.preview else MISSING,
            message=ended.left_out,
        )
        with doors.controller("report"):
            report_operation(str(run.pk), report, controller_id=WORKER)

    return carry_out


def _called_off(person: Principal) -> Callable[[OperationRequest], None]:
    """Switched off before its worker took it, which cancels what waits, then on again."""

    def carry_out(run: OperationRequest) -> None:
        resource = ManagedResource.objects.get(operations=run)
        for enabled in (False, True):
            with doors.page("control_plane:detail", key=resource.key):
                _ran(
                    "infrastructure.resource.update",
                    {"enabled": enabled},
                    principal=person,
                    target=resource.key,
                    key=f"example-switch-{run.pk}-{enabled}",
                )

    return carry_out


def _outlived(run: OperationRequest) -> None:
    """Its worker stopped renewing, and the next claim ended it: whether it ran is not known."""

    _claimed(run)
    _lapse(run)
    with doors.controller("claim"):
        claim_next_operation(WORKER, capabilities=CLAIMS_RUNS)


def _working(events: Events) -> Callable[[OperationRequest], None]:
    """Claimed, with its worker holding it through ``events`` so far."""

    def carry_out(run: OperationRequest) -> None:
        _claimed(run)
        with doors.controller("renew"):
            renew_operation(str(run.pk), controller_id=WORKER, events=_events(run.input["hosts"][0], events))
        OperationLease.objects.filter(operation=run).update(expires_at=timezone.now() + WORKING_LEASE)

    return carry_out


def _lapse(run: OperationRequest) -> None:
    lapsed = timezone.now() - timedelta(minutes=10)
    OperationRequest.objects.filter(pk=run.pk).update(claimed_at=lapsed - timedelta(minutes=5))
    OperationLease.objects.filter(operation=run).update(expires_at=lapsed)


def _times(pk, at) -> tuple[datetime, datetime]:
    """When a worker claims a run queued ``at``, and when it ends."""

    # A run queued a moment ago has not taken longer than the time since.
    now = timezone.now()
    claimed = min(at + timedelta(seconds=5) + share(timedelta(seconds=40), pk, "claimed"), now)
    return claimed, min(claimed + timedelta(seconds=30) + share(timedelta(minutes=4), pk, "took"), now)


def _dated(pk, at) -> None:
    """The run's own times, as long after it was queued as a worker would take,
    the moments its audit rows were dated to (``_times``)."""

    run = OperationRequest.objects.get(pk=pk)
    claimed, completed = _times(pk, at)
    dates: dict[str, Any] = {"claimed_at": claimed if run.claimed_at else None}
    if run.completed_at:
        dates["completed_at"] = completed if run.claimed_at else at + (completed - claimed)
    OperationRequest.objects.filter(pk=pk).update(
        updated_at=dates.get("completed_at") or dates["claimed_at"] or at, **dates
    )


# The key of the example login a machine refused, as authorized_keys takes it.
REFUSED_KEY = "ssh-ed25519 AAAAExampleRefusedLoginKey"


def logins(refused: str = "") -> None:
    """Each profile's logins tried as HQ asks on its clock, its own work's
    job asking, claimed by their workers and reported: the machine named
    ``refused`` refused the read login's key; every other login let the
    worker in."""

    for profile in PROFILES:
        note_automation(profile)
    job = run_for_host(automation_logins.TRY)["job"]
    for profile in Job.objects.get(pk=job).result["asked"]:
        with doors.controller("claim"):
            claimed = claim_next_operation(WORKER, capabilities=((OPERATION_KIND, "try-logins"),), profile=profile)
        operation = OperationRequest.objects.get(pk=claimed["operation"]["id"])
        tried = [
            _tried(host, profile, refused=host == refused and profile == "read") for host in operation.input["hosts"]
        ]
        report = ControllerReport(success=True, observed_generation=operation.input["generation"], logins=tried)
        with doors.controller("report"):
            report_operation(str(operation.pk), report, controller_id=WORKER)


def _tried(host: str, profile: str, *, refused: bool) -> AutomationLoginRecord:
    """One login as the worker reports it."""

    # Each machine's SSH connection is named for it in the example estate.
    # Each profile logs in as an account of its own, as an operator's do.
    user = f"hq-{profile}".replace("_", "-")
    return AutomationLoginRecord(
        connection_ref=host,
        machine=host,
        profile=profile,
        user=user,
        key=REFUSED_KEY,
        outcome="refused" if refused else "reached",
        said=f"{user}@192.0.2.10: Permission denied (publickey)." if refused else "",
    )


CHECKS_REVISION = _commit("Check a machine before and after its restart.")
_CHECKS = (
    procedure(
        "reboot_readiness",
        "reboot_inhibitors",
        {
            "id": "homelab.reboot_readiness",
            "effect": "read",
            "timeout_seconds": 60,
            "retry": "safe",
            "recovery": ["Repeat the check once the machine's login manager answers."],
            "investigates": ["reboot-pending"],
        },
        title="Check nothing holds off a restart",
        preconditions=[],
        verification=[],
        argument_spec={"short_description": "Count the locks that hold off a shutdown", "options": {}},
    ),
)
# What a check of logind's locks states, and what a schedule refused for want of its unit says.
NOTHING_BLOCKS = Ended(Ending.SUCCEEDED, "0 blocking and 1 delaying shutdown locks")
LOCK_BLOCKS = Ended(Ending.SUCCEEDED, "1 blocking and 0 delaying shutdown locks")
UNIT_MISSING = Ended(
    Ending.TASK_FAILED,
    events=(
        ("Ask systemd whether the restart unit loads from its template", "ok", ""),
        (
            "Require the restart unit to load",
            "failed",
            (
                f"restart-at@03:00.service does not load on {MACHINE} (LoadState=not-found), "
                "so apply host.yml's host-jobs play through host_apply first."
            ),
        ),
    ),
)
_RESTART_KIND = "host.reboot"
WAITING_SINCE = "2026-12-01T03:00:00Z"
SCHEDULED_AT = Ended(Ending.SUCCEEDED, "restarts at 03:00 (03:00 on its clock), with 1 delaying shutdown locks")


def restarting(owner, stand: str) -> None:
    """The machine's waiting restart with ``owner``'s playbooks that check it
    and schedule it adopted, standing as ``stand`` says: "unread" before
    HQ's check, "ready" once it found nothing blocking, "unread-since" once
    the machine was then read no more, "blocked" once it found a lock, "asked" with the agent's schedule held for ``owner``,
    "cleared" once the flag went while that schedule waited, and HQ asked its check,
    "refused" once ``owner``'s schedule failed for want of its unit,
    "scheduled" once it holds and the machine answered no more, "cancelled" once a reading after it holds
    none, "verifying" once the machine is back and HQ's check runs, and
    "verified" once that check found it came back."""

    person = web_principal(owner)
    found = catalog((*PROCEDURES, _SCHEDULE_RESTART, *_CHECKS), CHECKS_REVISION)
    _adopt(_scanned("example-scan-checks", found, "Read the playbooks.", timedelta(days=2)), person)
    _freed(MACHINE)
    # One moment, so each build's restart is filed under the same key.
    _restart_read(since=WAITING_SINCE)
    key = f"{RESTART.name}:{next(name for name, each in RESTART.now().items() if each.host == MACHINE)}"
    if stand == "unread":
        return
    _checked(LOCK_BLOCKS if stand == "blocked" else NOTHING_BLOCKS, timedelta(hours=10))
    schedule = operation_registry()[_SCHEDULE_RESTART["declaration"]["id"]]
    at = {"restart_schedule_at": "03:00"}
    if stand in ("asked", "cleared"):
        agent = token_principal(CLAIMS, MCP_INTERFACE)
        with doors.mcp():
            observe(agent)
        ruled(owner, capability_name(schedule.id), CapabilityRule.Rule.APPROVE)
        _asked(schedule, MACHINE, agent, timedelta(minutes=5), _reported(SCHEDULED_AT), approver=None, parameters=at)
        if stand == "cleared":
            _restart_read(pending=False, since="", packages=[])
            with doors.controller("sweep"):
                ask_due((_RESTART_KIND,), principal=internal_principal(doors.CONTROLLER))
        return
    if stand == "unread-since":
        late_reading(_RESTART_KIND)
    if stand in ("ready", "unread-since", "blocked"):
        return
    ended = UNIT_MISSING if stand == "refused" else SCHEDULED_AT
    with numbered(_FIXES):
        _asked(
            schedule,
            MACHINE,
            person,
            timedelta(hours=9),
            _reported(ended),
            approver=person,
            instance=key,
            parameters=at,
        )
    if stand == "refused":
        return
    if stand == "scheduled":
        _restart_read(scheduled_action="reboot", scheduled_at=stamp(-timedelta(hours=7)))
        ProviderInventory.objects.filter(kind=_RESTART_KIND).update(reachable=False, error="No answer in time.")
    elif stand == "cancelled":
        _restart_read()
    else:
        _restart_read(pending=False, since="", packages=[], read_at=stamp(timedelta(minutes=10)))
        _checked(_came_back(timedelta(minutes=6)), timedelta(minutes=5), working=stand == "verifying")
        with doors.controller("sweep"):
            close_ended()


def _restart_read(**change: Any) -> None:
    """The machine's restart read again now, as ``change`` says it stands."""

    amend(_RESTART_KIND, change={"read_at": stamp(), **change})


def _checked(ended: Ended, ago: timedelta, *, working: bool = False) -> None:
    """HQ's checks of the restart asked ``ago`` as a sweep would ask them,
    each carried out as ``ended`` says, or still running where ``working``."""

    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"):
        ask_due((_RESTART_KIND,), principal=hq)
    for run in OperationRequest.objects.filter(instance__workflow=RESTART.name, state=OperationRequest.State.QUEUED):
        at = timezone.now() - ago
        OperationRequest.objects.filter(pk=run.pk).update(created_at=at, updated_at=at)
        _carry_out(run, at, _working(()) if working else _reported(ended))
