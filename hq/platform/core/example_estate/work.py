"""HQ's own side: the repositories it reads, the units it ships, and months of
scheduled work behind it."""

import re
from datetime import timedelta
from typing import Any, Literal

from django.utils import timezone

from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
from hq.domains.control_plane.observations.forgejo import REPOSITORY_KIND as SERVERS_KIND
from hq.domains.control_plane.observations.github import (
    ALLOWANCE_KIND,
    CODE_SCANNING,
    DEPENDENCY_RUN_KIND,
    INSTALLATION_KIND,
    LEAKED_CREDENTIALS,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WEBHOOK_KIND,
    WORKFLOW_RUN_KIND,
)
from hq.domains.control_plane.observations.github_pulls import FAILURES_KEPT
from hq.domains.control_plane.observations.host import (
    CONTROLLER_UNIT,
    DRIFT_UNIT,
    GLANCE_UNIT,
    HEALTH_KIND,
    RENDER_STATUS_KIND,
    UNIT_KIND,
    HostRehearsalRecord,
)
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, RUNTIME_KIND
from hq.domains.control_plane.observations.public_registry import DIGEST_KIND, IMAGE_KIND, VULNERABILITY_KIND
from hq.domains.control_plane.provider_adapters import github as delivery
from hq.domains.control_plane.provider_adapters.contracts import UNOFFERED
from hq.domains.control_plane.provider_adapters.github import granting
from hq.domains.control_plane.provider_adapters.github_account import account_key
from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.platform.application import (
    automation_runs,
    deploy_outcomes,
    inbound_testing,
    outbound_work,
    public_registry,
    reading_due,
    release_snapshots,
    sweep_verdict,
    unit_timers,
)
from hq.platform.application.adoption import adopt_discovered
from hq.platform.application.capabilities import run_capability
from hq.platform.application.conditions import DEGRADED, READY
from hq.platform.application.containers.findings import UPDATE as IMAGE_UPDATE
from hq.platform.application.freshness import cadence
from hq.platform.application.github_account import CONNECT
from hq.platform.application.github_estate_testing import check_runs
from hq.platform.application.github_findings import TAKEN
from hq.platform.application.host_work import declare_readings, read_here
from hq.platform.application.labels import short_commit
from hq.platform.application.oci_registry import RegistryPrivate
from hq.platform.application.references import Kind
from hq.platform.application.release_measures import (
    ANONYMOUS,
    CPU,
    PASS_CPU,
    PASSES,
    PEAK,
    UNIT_RUN,
    Measure,
    Measurement,
    Testbed,
)
from hq.platform.application.release_snapshots import KeptRelease
from hq.platform.application.report_testing import refused_part
from hq.platform.application.resource_operations import end
from hq.platform.application.security import internal_principal, web_principal
from hq.platform.application.sweep import ADOPT
from hq.platform.core import bindings
from hq.platform.core.audit import stamped
from hq.platform.core.models import LinkedAccount, ReleaseSnapshot

from . import doors, events, rehearsals
from .docker import HOST_NETWORK, HOST_NETWORK_PORT
from .names import (
    APPLY_REVISION,
    BUILT,
    CADDY_FOLDERS,
    CONTAINERS,
    DRAFTED,
    EDGE,
    FIREWALL,
    FORGEJO,
    FORMS,
    GITHUB,
    GITHUB_LOGIN,
    HQ,
    MACHINE,
    NEWER,
    OPENED,
    OWNER_NAME,
    PUSHED,
    SERVERS,
    SERVERS_URL,
    SOURCES,
    UPDATER,
    back,
    container_id,
    digest,
    hexed,
    image_ref,
    iso,
    published,
    release_tag,
    share,
    since,
    stamp,
)
from .open_work import everyday
from .sweep import amend, store
from .testing import as_production

# The repositories HQ's GitHub App reads, each kept the way the repo checks ask.
REPOSITORIES = ("hq", "homelab", "photo-library", "media-server", "git-server", "backups", "dotfiles")
# The one archived on GitHub after its project was made (``history.archived``).
ARCHIVED = "dotfiles"
# The repository the owner is working in.
UPDATED = "photo-library"
# The repository each app's Compose files live in, under ``compose/<app>/``,
# and the app whose update is open once one is (``update_opened``).
APPS = "homelab"
UPDATED_APP = "home-automation"
# The app whose update the apps repository holds open beside it once each app
# stands in a state of its own: the DNS server every name resolves through.
RESOLVER_APP = "adguard"
# The repositories HQ opens dependency updates for.
OPTED_IN = (UPDATED, APPS)
# The apps whose Compose files the apps repository holds: every container but
# HQ, which its own pipeline releases.
HELD_APPS = tuple(name for name, _port, _image in CONTAINERS if name != "hq")
# How many runs of each piece of HQ's own work on a clock to show.
RUNS = 3
# How long until the next of each.
NEXT_IN = timedelta(minutes=7)
# How long a starter that waits on a file rather than a clock goes between
# starts, for spreading its last start.
_PATH_EVERY = timedelta(hours=1)
_CLOCK = re.compile(r"\d{2}:\d{2}")


def _declared(name: str) -> dict[str, str]:
    """Each key the unit file ``name`` under deploy/systemd sets, its first
    value; an instance's from its template, with its instance for ``%i``."""

    base, at, rest = name.partition("@")
    instance, _, kind = rest.rpartition(".")
    found: dict[str, str] = {}
    # A drop-in is read at its own path, a template's drop-in included.
    for line in (
        (unit_timers.SYSTEMD / (f"{base}@.{kind}" if at and "/" not in name else name)).read_text().splitlines()
    ):
        key, sep, value = line.partition("=")
        if sep and not key.startswith("#"):
            found.setdefault(key.strip(), value.strip().replace("%i", instance))
    return found


def _every(name: str, declared: dict[str, str]) -> timedelta | None:
    """How often the timer ``name`` starts its unit, None for a path unit."""

    if not name.endswith(".timer"):
        return None
    if "OnCalendar" in declared:
        return unit_timers.every(name)
    key = next(key for key in ("OnUnitActiveSec", "OnUnitInactiveSec") if key in declared)
    return unit_timers.span(name, key)


def _shipped() -> list[dict]:
    """systemd's word on each unit deploy/systemd ships, each titled by its
    unit file: a timer or path waiting, the service it starts done when it
    last started it, any other service running, a socket listening and a
    mount mounted. A template stands only as the instance a starter names or
    a drop-in wants."""

    files = sorted(path.name for path in unit_timers.SYSTEMD.iterdir() if path.is_file() and "@." not in path.name)
    files += sorted(
        wanted
        for drop_in in unit_timers.SYSTEMD.glob("*.d/*.conf")
        for wanted in _declared(str(drop_in.relative_to(unit_timers.SYSTEMD))).get("Wants", "").split()
    )
    loaded = {"load": "loaded", "read_at": stamp()}
    up = {**loaded, "file_state": "enabled", "active": "active", "started_at": stamp(timedelta(days=12))}
    # Each deploy starts HQ's web unit again.
    deployed = {"started_at": stamp(rehearsals.ended(rehearsals.RUNNING))}
    found: list[dict[str, Any]] = []
    started: dict[str, timedelta] = {}
    for name in files:
        declared = _declared(name)
        title = declared.get("Description", "")
        if name.endswith((".timer", ".path")):
            service = declared.get("Unit") or f"{name.rpartition('.')[0]}.service"
            every = _every(name, declared)
            calendar = declared.get("OnCalendar")
            # systemd's "daily" is midnight.
            clock = _CLOCK.search(calendar or "")
            last = since(clock[0] if clock else "00:00", name) if calendar else share(every or _PATH_EVERY, name)
            unit = {**loaded, "unit": name, "title": title, "file_state": "enabled", "active": "active"}
            unit |= {"sub": "waiting", "activates": service}
            if every is not None:
                unit |= {"last_trigger_at": stamp(last), "next_elapse_at": stamp(last - every)}
            found.append(unit)
            started[service] = min(last, started.get(service, last))
        elif name.endswith(".socket"):
            found.append({**up, "unit": name, "title": title, "sub": "listening"})
        elif name.endswith(".mount"):
            found.append({**up, "unit": name, "title": title, "sub": "mounted"})
    for service, last in started.items():
        title = _declared(service).get("Description", "")
        found.append(
            {
                **loaded,
                "unit": service,
                "title": title,
                "file_state": "static",
                "active": "inactive",
                "sub": "dead",
                "result": "success",
                "main_code": 1,
                "started_at": stamp(last),
                "ended_at": stamp(last - timedelta(seconds=6)),
                "condition": "yes",
                "condition_at": stamp(last),
            }
        )
    found.extend(
        {**up, "unit": name, "title": _declared(name).get("Description", ""), "sub": "running"}
        | (deployed if name == "severino-hq-web.service" else {})
        for name in files
        if name.endswith(".service") and name not in started
    )
    return found


# How long ago the release production runs was merged, minutes before GitHub recorded its deploy.
MERGED = rehearsals.ended(rehearsals.RUNNING) + timedelta(minutes=8)


def repositories():
    at = timezone.now()
    access = {
        "collaborators": [{"login": "example", "role": "admin"}],
        "token": "read",
        "token_approves_reviews": False,
        "visibility": "private",
        "allowed_actions": "all",
        "pinning_required": True,
        "vulnerability_alerts": True,
        # A private repository's plan offers this and no scanning.
        "security": {"dependabot_security_updates": "enabled"},
    }

    pushed = {name: back(timedelta(days=place + 1), name, "pushed") for place, name in enumerate(REPOSITORIES)}
    pushed |= {"hq": at - PUSHED, UPDATED: at - DRAFTED}

    def repository(name):
        # Production runs the head of HQ's main.
        head = rehearsals.RUNNING.sha if name == "hq" else hexed("head", name, length=40)
        record = {
            "connection_ref": GITHUB,
            "repository": f"example/{name}",
            # One is read before what its events have told since (``events.github_told``).
            "read_at": iso(timedelta(minutes=8 if name == "homelab" else 1)),
            "url": f"https://github.com/example/{name}",
            "default_branch": "main",
            "pushed_at": pushed[name].isoformat(),
            "head": {"sha": head} | ({"date": iso(MERGED)} if name == "hq" else {}),
            "check_runs": check_runs(Lint="success", Test="success", Build="success", Compose="success"),
            "alerts": {"dependabot": {}},
            "private": True,
            "archived": name == ARCHIVED,
            # Each repository's deploy key last used when its machine last pulled it.
            "access": {
                **access,
                "deploy_keys": [
                    {
                        # Named by its owner as a key often is, after what it pulls and where.
                        "title": f"{name}-pull on {MACHINE}",
                        "read_only": True,
                        "last_used": back(share(timedelta(days=6), name), name).isoformat(),
                    }
                ],
            },
            "variables": [],
            "pins": [],
            "called_workflows": [],
        }
        if name == "hq":
            # Production's releases, as many as the reading keeps (``rehearsals``).
            record["deployments"] = [_deployment(release) for release in rehearsals.RELEASES]
            record["environments"] = [
                {"name": "production", "reviewers": [GITHUB_LOGIN], "wait_minutes": 0, "branches": "protected"}
            ]
            # Its default branch's rules, with checks its pull requests run
            # that they do not require, and the runner its deploys run on.
            required = ["lint", "test (3.13)", "test (3.14)"]
            record["rules"] = {"pull_request": True, "required_checks": required, "blocks_force_push": True}
            record["pull_request_checks"] = [*required, "browser (webkit)", "docs"]
            record["check_runs"] = check_runs(**dict.fromkeys(record["pull_request_checks"], "success"))
            record["runners"] = [{"name": "docker-host-01", "status": "online", "busy": False}]
            # Its own Renovate workflow updates it, so HQ's run is not offered.
            record["runs"] = [
                {
                    "name": "Renovate",
                    "url": f"https://github.com/example/{name}/actions/runs/4093",
                    "status": "completed",
                    "conclusion": "success",
                    "event": "schedule",
                    "branch": "main",
                    "sha": head,
                    "created_at": iso(timedelta(minutes=55)),
                }
            ]
        if name == "backups":
            # No ruleset holds its default branch, which GitHub answers with
            # every rule off, while its pull requests run a check.
            record["rules"] = {
                "pull_request": False,
                "reviews": 0,
                "required_checks": [],
                "blocks_force_push": False,
                "blocks_deletion": False,
            }
            record["pull_request_checks"] = ["test"]
            record["check_runs"] = check_runs(test="success")
        if name == UPDATED:
            record.update(everyday(name))
            record["access"]["allowed_actions"] = "selected"
            # Its tests alone use what this alert names.
            record["alerts"] = {"dependabot": {"medium": 1}}
            record["dependabot_alerts"] = [
                {
                    "number": 12,
                    "package": "example-test-runner",
                    "ecosystem": "npm",
                    "manifest_path": "web/package-lock.json",
                    "severity": "medium",
                    "scope": "development",
                    "first_patched_version": "3.2.1",
                    "url": f"https://github.com/example/{name}/security/dependabot/12",
                }
            ]
        if name == APPS:
            record["compose"] = [f"compose/{app}/compose.yaml" for app in sorted(HELD_APPS)]
            record["compose_images"] = [_service(BUILT, build=True), DNS_SERVER]
            record["updater"] = UPDATER
            record["caddy_folders"] = [each for each in CADDY_FOLDERS if each["server"] != EDGE]
            record["firewalls"] = [FIREWALL]
            record["forms"] = FORMS
            # Two commits since its machine last applied it, neither moving a pin.
            relayed = hexed("relayed", name, length=40)
            record["history"] = [
                _landed(head, "Say how the apps are laid out", relayed),
                _landed(relayed, "Say who answers for each app", APPLY_REVISION),
                _landed(APPLY_REVISION, "Apply each app's Compose pins.", "", *HELD_APPS),
            ]
        return record

    _store_repositories([repository(name) for name in REPOSITORIES])
    store(
        SERVERS_KIND,
        {
            "connection_ref": FORGEJO,
            "repository": SERVERS,
            "url": SERVERS_URL,
            "default_branch": "main",
            "head": {"sha": hexed("head", SERVERS, length=40)},
            "caddy_folders": [each for each in CADDY_FOLDERS if each["server"] == EDGE],
            "read_at": iso(timedelta(minutes=4)),
        },
    )
    # The App's hourly allowance as this sweep began, and what the sweep spent.
    store(
        ALLOWANCE_KIND,
        {
            "connection_ref": GITHUB,
            "installation": 41,
            "account": "example",
            "limit": 5000,
            "used": 212,
            "remaining": 4788,
            "resets_at": iso(-timedelta(minutes=38)),
            "started_at": iso(timedelta(minutes=4)),
            "spent": 37,
        },
    )
    # The App's installation.
    store(
        INSTALLATION_KIND,
        {
            "connection_ref": GITHUB,
            "installation": 41,
            "account": "example",
            "app": "severino-hq",
            "url": "https://github.com/settings/installations/41",
            "repositories": [f"example/{name}" for name in REPOSITORIES],
            "permissions": granting(credential_permissions("github_app", manages=True)),
        },
    )
    # This morning's update run of the opted-in repositories, finished
    # cleanly, one app's branch held until its release is old enough.
    started = timedelta(hours=5)
    store(
        DEPENDENCY_RUN_KIND,
        {
            "owner": "example",
            "repositories": [f"example/{name}" for name in OPTED_IN],
            "outcome": "ok",
            "exit_code": 0,
            "started_at": iso(started),
            "finished_at": iso(started - timedelta(minutes=6)),
            "branches": [held_branch()],
        },
        age=started,
    )
    # Production runs what main pins, as the controller reports it.
    deploys = {
        "repository": "example/hq",
        "branch": delivery.MAIN_BRANCH,
        "production": delivery.CURRENT,
    }
    ManagedResource.objects.create(
        key="delivery",
        kind=delivery.KIND,
        spec=deploys,
        status={**deploys, "extensions": []},
        observed_generation=1,
        last_observed_at=at,
        conditions=[{"type": READY, "status": True, "reason": "Reconciled", "message": ""}],
    )
    store(delivery.KIND, {**deploys, "extensions": []})
    store(
        "github.webhook",
        {
            "connection_ref": GITHUB,
            "app": "severino-hq",
            "client_id": "Iv23example",
            "owner": "example",
            "events": list(TAKEN),
            "deliveries": events.delivered(),
        },
    )
    store(
        "github.profile",
        {
            "login": "example",
            "name": " ".join(OWNER_NAME),
            "bio": "Runs a small homelab.",
            "url": "https://github.com/example",
            "public_repos": 4,
            "followers": 12,
            "following": 9,
            "created_at": "2016-05-21T18:04:00Z",
            "company": "Example Co",
            "location": "Fairview, IL",
            "website": "https://example.com",
            "social": "example",
            "public_gists": 3,
            "hireable": True,
            "starred": 38,
            "watched": _watched(),
        },
    )


# The projects the estate runs, starred on GitHub to follow their releases:
# image, what it is, its language, its stars, and how long ago it was
# starred; newest first, as GitHub lists an account's stars.
STARRED = (
    ("home-automation", "Home automation server images, rebuilt weekly.", "Shell", 410, 260),
    ("immich", "Self-hosted photo and video management.", "TypeScript", 58_400, 300),
    ("jellyfin", "The free software media system.", "C#", 39_200, 330),
    ("adguard", "Network-wide ads and trackers blocking DNS server.", "Go", 27_600, 380),
    ("caddy", "Fast and extensible web server with automatic HTTPS.", "Go", 58_900, 395),
    ("portainer", "Making Docker and Kubernetes management easy.", "TypeScript", 32_300, 410),
)


def _watched(newer=NEWER):
    """Each starred project's latest release: the version that runs, or the
    ``newer`` one where there is one, as the registries report them."""

    tags = {name: image_ref(image).tag for name, _port, image in CONTAINERS}
    watched = []
    for name, about, language, stars, days in STARRED:
        source = SOURCES[name]
        tag = newer.get(name, tags[name])
        tagged = release_tag(name, tag)
        watched.append(
            {
                "name": source.removeprefix("https://github.com/"),
                "url": source,
                "description": about,
                "language": language,
                "stars": stars,
                "starred_at": stamp(timedelta(days=days)),
                "release": {
                    "tag": tagged,
                    "url": f"{source}/releases/tag/{tagged}",
                    "published_at": published(name, tag).isoformat(),
                },
                "advisories": [],
            }
        )
    return watched


def rules_short():
    """The backups repository short of the rules it is held to: its workflow
    token can write and its vulnerability alerts are off."""

    def loosened(record):
        return {**record, "access": {**record["access"], "token": "write", "vulnerability_alerts": False}}

    amend(REPOSITORY_KIND, change=loosened, repository="example/backups")


def readings_aged():
    """The update run's reading past its tolerance, the hourly allowance
    failing on its last try, and the events Worker's answers by route: each
    standing the Controller page lists a reading in.
    Each image's registry reading past its tolerance too, so the containers
    page says its Updates are out of date, and the certificate's last reading,
    so it could not be checked, and the proxies' reading, so each service
    behind one stands as it was last read. The host health reading past its tolerance
    too, and HQ's daily try to run the playbook that states it refused by the
    runs already on its machines."""

    late_reading(DEPENDENCY_RUN_KIND)
    certificate_late = cadence(CERTIFICATE_KIND).stale_after + timedelta(hours=3)
    ManagedResource.objects.filter(kind=CERTIFICATE_KIND).update(last_observed_at=timezone.now() - certificate_late)
    amend(IMAGE_KIND, change={"read_at": stamp(cadence(IMAGE_KIND).stale_after + timedelta(hours=3))})
    store(
        ALLOWANCE_KIND,
        reachable=False,
        observed_at=None,
        error="GitHub did not answer in time.",
        detail="context deadline exceeded",
    )
    # The events Worker's answers refused as the controller words an answer
    # it could not decode: HQ's words, the decoder's own behind them.
    unread = refused_part(
        "answers",
        reason="Cloudflare's Analytics Engine rows could not be read",
        detail="json: cannot unmarshal string into Go struct field .0.requests of type int",
    )
    ProviderInventory.objects.filter(kind=WORKER_KIND).update(refused_parts=clean_refused_parts(WORKER_KIND, [unread]))
    late_reading("caddy.route")
    health_late()
    outbound_work.run_for_host(automation_runs.READS)


def health_late():
    """The host health reading past its tolerance."""

    late_reading(HEALTH_KIND)


def late_reading(kind: str) -> None:
    """``kind``'s reading past its tolerance."""

    late = cadence(kind).stale_after + timedelta(hours=3)
    ProviderInventory.objects.filter(kind=kind).update(observed_at=timezone.now() - late)


def _store_repositories(records: list[dict]) -> None:
    """Each repository's record, and its ``pull_requests`` and ``runs`` as the
    readings taken in its pass, each naming the repository."""

    pulls, runs = [], []
    for record in records:
        named = {"connection_ref": record["connection_ref"], "repository": record["repository"]}
        pulls += [{**named, **pull} for pull in record.pop("pull_requests", ())]
        runs += [{**named, **run} for run in record.pop("runs", ())]
    # As the controller words GitHub's answer for a feature left off: HQ's words, GitHub's own behind them.
    unoffered = [
        {
            "part": part.name,
            "refusal": UNOFFERED,
            "reason": "not on the plan, or off in the settings",
            "detail": f"{feature} is not enabled for this repository.",
            "scope": record["repository"],
            "connection_ref": GITHUB,
        }
        for record in records
        for part, feature in ((CODE_SCANNING, "Code scanning"), (LEAKED_CREDENTIALS, "Secret scanning"))
    ]
    store(REPOSITORY_KIND, *records, refused_parts=unoffered)
    store(PULL_REQUEST_KIND, *pulls)
    store(WORKFLOW_RUN_KIND, *runs)


def app_update(name, app=UPDATED_APP, number=None, newer=OPENED):
    """Renovate's update of ``app``'s pin to the release ``newer`` names,
    checks passing, as GitHub lists the pull request and the reading loads
    its Compose file at base and head."""

    number = number or (61 if app == HELD_APP else 58)
    image = next(image for container, _port, image in CONTAINERS if container == app)
    ref = image_ref(image)
    after = f"{ref.name}:{newer[app]}@{digest(ref.name, newer[app])}"
    url = f"https://github.com/example/{name}"
    return {
        "number": number,
        "title": f"Update {ref.repository} Docker tag to {newer[app]}",
        "url": f"{url}/pull/{number}",
        "author": UPDATER,
        "draft": False,
        "created_at": iso(timedelta(days=2)),
        "updated_at": iso(timedelta(hours=4)),
        "head": hexed("update", name, app, length=40),
        "base": hexed("head", name, length=40),
        "branch": f"renovate/{app}",
        "base_branch": "main",
        "head_repository": f"example/{name}",
        "labels": ["dependencies"],
        "check_runs": [
            check_run("validate", "success", timedelta(hours=4), seconds=58),
            check_run("scan", "success", timedelta(hours=4), seconds=131),
        ],
        "files": [{"path": f"compose/{app}/compose.yaml", "app": app}],
        "changed_files": 1,
        "apps": [
            {
                "app": app,
                "read": True,
                "images": [{"service": app, "before": f"{image}@{digest(ref.name, ref.tag)}", "after": after}],
            }
        ],
    }


def update_opened(name: str = APPS, *also: str, app: str = UPDATED_APP) -> dict:
    """Renovate's update of ``app`` open in the repository ``name``,
    which holds the apps, its checks passing: it changes ``also`` in the app's folder. Returns it."""

    update = app_update(name, app)
    folder = [{"path": f"compose/{app}/{each}", "app": app} for each in also]
    update |= {"files": [*update["files"], *folder], "changed_files": 1 + len(also)}
    amend(REPOSITORY_KIND, change={"updater": UPDATER}, repository=f"example/{name}")
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{name}"} | update)
    amend("github.profile", change={"watched": _watched(OPENED)})
    return update


def check_run(name, conclusion, age, *, seconds=0):
    """One check of a pull request's head as GitHub's check run says it: run
    ``seconds`` from ``age`` ago, or still running given no ``conclusion``."""

    url = f"https://github.com/example/{APPS}/actions/runs/{hexed(name, length=8)}"
    run = {"name": name, "status": "in_progress", "conclusion": "", "started_at": iso(age), "url": url}
    if not conclusion:
        return {**run, "completed_at": None}
    done = iso(age - timedelta(seconds=seconds))
    return {**run, "status": "completed", "conclusion": conclusion, "completed_at": done}


def jobs():
    """Each piece of scheduled work, done on time and done well, a few times over."""

    clocked = [(work, every) for work in outbound_work.host_work() if (every := work.every) is not None]
    for declared, every in clocked:
        for run in range(RUNS, 0, -1):
            _ran(declared, every * run - _next_in(declared.name, every))
    looked_up()


def _next_in(name: str, every: timedelta) -> timedelta:
    """How long until ``name`` runs next: a part of its cadence of its own, and never due already."""

    return NEXT_IN + share(every - 2 * NEXT_IN, name)


def looked_up():
    """What the last sweep and the last registry refresh read, each due again when the next is."""

    public_registry.list_subjects()
    declare_readings()
    swept = dict(ProviderInventory.objects.values_list("kind", "records"))
    now = timezone.now()
    sweep_verdict.settle_steps(now, (*sweep_verdict.SweepStep,))
    sweep_verdict.rows_reported(
        {kind: {"ok": True, "records": swept.get(kind, [])} for kind in sweep_verdict.clocks()}, now
    )
    for kind, every in read_here().items():
        taken = reading_due.take(
            kind, every, 1000, timezone.now() - timedelta(days=1) + _next_in(kind, timedelta(days=1))
        )
        reading_due.stored(taken, taken.subjects)


def _ran(declared, ago):
    """One run the scheduler asked for, ended through the runner so its row in
    the log is the one a real run writes, dated to when it finished."""

    finished = timezone.now() - ago
    with stamped(lambda *_: {"created_at": finished}):
        job = runner.run(
            declared.name,
            declared.label,
            lambda _progress: {},
            principal=internal_principal(runner.SCHEDULER),
            request={outbound_work.SUBJECT_FIELD: ""},
        )
    took = timedelta(seconds=2) + share(timedelta(seconds=40), declared.name, ago)
    Job.objects.filter(pk=job.pk).update(
        created_at=finished - took - timedelta(seconds=1),
        started_at=finished - took,
        finished_at=finished,
        heartbeat_at=finished,
    )


def _take_on_units() -> None:
    """Each unit the release ships declared, as the controller's sweep takes
    them on (``sweep.record_sweep``), so a unit's verbs are presses."""

    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"), bindings.audit_operation(operation=ADOPT, principal=hq):
        adopt_discovered(UNIT_KIND, principal=hq)


def _deployment(release: rehearsals.Release) -> dict:
    """A release as GitHub's reading of production's deployments records it."""

    ended = rehearsals.ended(release)
    running = release is rehearsals.RUNNING
    run = 4090 - 10 * rehearsals.RELEASES.index(release) if release in rehearsals.RELEASES else 4100
    return {
        "environment": "production",
        "sha": release.sha,
        "image": release.image,
        "state": "success" if running else "inactive" if release.went_live else "failure",
        "outcome": release.outcome,
        "created_at": iso(ended + timedelta(minutes=6)),
        "state_at": iso(ended),
        "ended_at": iso(ended),
        "url": f"https://github.com/example/hq/actions/runs/{run}",
        "approved_by": GITHUB_LOGIN,
        "subject": release.subject,
        **(
            {
                "pull_request": {
                    "number": release.pull,
                    "title": release.subject,
                    "url": f"https://github.com/example/hq/pull/{release.pull}",
                }
            }
            if release.pull
            else {}
        ),
    }


def _queued() -> dict:
    """The next release (``rehearsals.APPROVED``) as Deploy records it before
    its reviewer approves: waiting for approval, no one's approval, no outcome."""

    recorded = iso(timedelta(minutes=19))
    unended = {"outcome", "ended_at", "approved_by"}
    held = {key: value for key, value in _deployment(rehearsals.APPROVED).items() if key not in unended}
    awaiting = deploy_outcomes.standings()[deploy_outcomes.AWAITING]
    return {**held, **awaiting, "created_at": recorded, "state_at": recorded}


def unheld(record: dict) -> dict:
    """A repository's record with nothing waiting on its reviewer: no run held, no release queued."""

    awaiting = deploy_outcomes.standings()[deploy_outcomes.AWAITING]
    deployments = [each for each in record.get("deployments", ()) if each.get("description") != awaiting["description"]]
    return {**record, "waiting": [], "deployments": deployments}


def releases() -> None:
    """What HQ read of itself once each release went live: the running one's
    as a sweep takes it from the readings just stored, every one before it
    once its container had run ``SETTLE``, and the Mac's reports of the releases
    before those, imported."""

    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"), bindings.audit_operation(operation=release_snapshots.TAKE, principal=hq):
        # Settled as production would: HQ finds its own container and knows its revision.
        with as_production():
            if release_snapshots.settle() is None:
                raise RuntimeError("The release production runs kept no snapshot from the estate's readings.")
        for at, release in enumerate(rehearsals.RELEASES[1:], 1):
            if release.went_live and not release.again:
                release_snapshots.keep(release.sha, release_readings(release, at))
        for at in range(len(rehearsals.MEASURED_ON_THE_MAC)):
            release_snapshots.keep(*rehearsals.reported(at))


def release_readings(release: rehearsals.Release, at: int) -> KeptRelease:
    """What ``release``'s rehearsal measured, and what HQ read of itself once
    its container had run ``SETTLE``, where it ran that long."""

    def production(measure: Measure, value: float, subject: str = "") -> Measurement:
        return Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.PRODUCTION)

    live = (
        production(ANONYMOUS, release.memory_mb * 1_048_576),
        production(PEAK, (release.memory_mb + 24) * 1_048_576),
        production(CPU, 0.015 + at % 3 * 0.003),
        production(PASS_CPU, 0.052 + at % 3 * 0.007),
        production(PASSES, 196 + at % 4 * 11),
        production(UNIT_RUN, 2 + at % 2, GLANCE_UNIT),
        production(UNIT_RUN, 3, DRIFT_UNIT),
    )
    kept = release_snapshots.rehearsed(HostRehearsalRecord.model_validate(rehearsals.rehearsal(release)))
    return kept.model_copy(
        update={
            "went_live_at": timezone.now() - rehearsals.ended(release),
            "failed": release.failed,
            "measurements": (*kept.measurements, *(live if release.read_live else ())),
        }
    )


def hq_as_run() -> None:
    """HQ as production runs it: on the host's network, its image private as a
    composition carrying private packages is (its registry refuses an
    anonymous read), so its packages are those of the public image its labels
    say it was built on."""

    image = image_ref(next(image for name, _port, image in CONTAINERS if name == "hq"))
    refused = str(RegistryPrivate.of(image))
    running, base = f"{image.name}@{image.digest}", f"{image.name}-host@{digest(image.name, 'host')}"
    packages = [
        f"pkg:deb/debian/{package}?arch=amd64&distro=debian-13.8"
        for package in ("bash@5.2.37-2", "libcap2@2.75-10", "ncurses-base@6.5-2", "zlib1g@1.3.1-1")
    ]
    # As OSV answers for Debian: no fixed version until one is packaged.
    known = [
        {
            "id": f"DEBIAN-CVE-2026-{number}",
            "package": package,
            "installed": installed,
            "severity": severity,
            "url": f"https://osv.dev/vulnerability/DEBIAN-CVE-2026-{number}",
        }
        for number, package, installed, severity in (
            ("0001", "ncurses-base", "6.5-2", "high"),
            ("0002", "bash", "5.2.37-2", "unimportant"),
        )
    ]
    listed = {"digest": base, "image": f"{image.name}-host", "packages": packages, "sbom": "CycloneDX"}
    read_at = {"read_at": stamp(timedelta(hours=3))}
    amend(
        DIGEST_KIND,
        {**listed, **read_at},
        change=lambda record: {"digest": running, "unread": refused, "read_at": record["read_at"]},
        digest=running,
    )
    amend(
        VULNERABILITY_KIND,
        {"digest": base, "checked": len(packages), "findings": known, **read_at},
        change=lambda _record: None,
        digest=running,
    )
    amend(
        IMAGE_KIND,
        change=lambda record: {"image": record["image"], "unread": refused, "read_at": record["read_at"]},
        image=image.name,
    )
    amend(CONTAINER_KIND, change={"network_mode": "host", "base": base}, name="hq")
    amend(RUNTIME_KIND, change={"network_mode": "host"}, container="hq")


def deploying_next() -> None:
    """HQ's next release (``rehearsals.APPROVED``) deploying a minute after the
    running one went live, which kept its rehearsal's figures as a sweep takes
    them from the readings, its container not yet up ``SETTLE``."""

    def went_live(record):
        record = unheld(record)
        running, *before = record["deployments"]
        live = {**running, "created_at": iso(timedelta(minutes=7)), "ended_at": iso(timedelta(minutes=1))}
        return {**record, "deployments": [live, *before]}

    amend(RUNTIME_KIND, change={"started_at": iso(timedelta(minutes=2)), "usage_read_at": iso()}, container="hq")
    amend(REPOSITORY_KIND, change=went_live, repository="example/hq")
    ReleaseSnapshot.objects.filter(commit=rehearsals.RUNNING.sha).delete()
    releases()
    # Its deploy under way: no outcome reported, so no end.
    began = deploy_outcomes.standings()[deploy_outcomes.DEPLOYING]
    approved = {"approved_by": GITHUB_LOGIN, **began, "state_at": iso(timedelta(minutes=1))}
    deploying = {**_queued(), **approved, "created_at": iso(timedelta(minutes=8))}
    amend(
        REPOSITORY_KIND,
        change=lambda record: {**record, "deployments": [deploying, *record["deployments"]]},
        repository="example/hq",
    )


def awaiting_deploy() -> None:
    """HQ's main moved past what production runs, to the commit its deploy
    waits on production's reviewer to take there (``rehearsals.APPROVED``),
    rehearsed before it asked."""

    rehearsals.passed_next(asked=False)
    sha, asked = rehearsals.APPROVED.sha, iso(timedelta(minutes=17))
    run = {
        "id": 4100,
        "name": "Deploy",
        "environments": ["production"],
        "sha": sha,
        "created_at": iso(timedelta(minutes=20)),
        "url": "https://github.com/example/hq/actions/runs/4100",
    }
    amend(
        REPOSITORY_KIND,
        change=lambda record: {
            **record,
            "head": {"sha": sha, "date": iso(timedelta(minutes=20))},
            "waiting": [run],
            "deployments": [_queued(), *record["deployments"]],
        },
        repository="example/hq",
    )
    job = {"name": "Approve", "status": "waiting", "started_at": asked, "url": f"{run['url']}/job/41003"}
    ran = {key: value for key, value in run.items() if key != "environments"}
    named = {"connection_ref": GITHUB, "repository": "example/hq", "branch": "main", "event": "push"}
    amend(WORKFLOW_RUN_KIND, {**named, **ran, "status": "waiting", "jobs": [job]})


def approved_late() -> None:
    """HQ's next release (``rehearsals.APPROVED``) approved after waiting on
    its reviewer longer than a deploy may run, an extension's pinned commit
    with it: the repository's read still holds its run waiting and its release
    queued, and GitHub's deployment_status event since says its deploy began.
    Its rehearsal passed."""

    awaiting_deploy()
    recorded, read = timedelta(minutes=50), timedelta(minutes=4)

    def waited(record):
        runs = [{**run, "created_at": iso(recorded + timedelta(minutes=1))} for run in record["waiting"]]
        queued, *before = record["deployments"]
        held = {**queued, "created_at": iso(recorded), "state_at": iso(recorded)}
        return {**record, "waiting": runs, "deployments": [held, *before], "read_at": iso(read)}

    amend(REPOSITORY_KIND, change=waited, repository="example/hq")
    rehearsals.passed_next()
    _behind("Deploy run 4100 is running", "running", _queued()["url"])
    began = {**deploy_outcomes.standings()[deploy_outcomes.DEPLOYING], "url": _queued()["url"]}
    inbound_testing.told(
        "example/hq",
        "deployment_status.created",
        rehearsals.APPROVED.sha,
        {**began, "image": rehearsals.APPROVED.image},
        at=timezone.now() - timedelta(minutes=3),
        asking=True,
    )


def restarted() -> None:
    """HQ restarted into its next release (``rehearsals.APPROVED``), main's
    newest commit, whose deploy GitHub has not recorded as ended: its image was
    composed of its pull request's head, and the container last read is the
    one it replaced."""

    approved_late()
    rehearsals.runs_next()
    amend(CONTAINER_KIND, change={"id": container_id("hq replaced")}, name="hq")


def units(*more: dict):
    """systemd's word on each unit HQ ships, then on ``more``, and the last credentials render."""

    # ``more`` stands in for the shipped unit of its name, titled as it is.
    shipped = _shipped()
    titles = {unit["unit"]: unit["title"] for unit in shipped}
    found = [unit for unit in shipped if unit["unit"] not in {each["unit"] for each in more}]
    # The controller's own pass reads the units, so it reads as running: its
    # start is this pass's, its end and result the pass's before.
    controller = next(unit for unit in found if unit["unit"] == CONTROLLER_UNIT)
    controller.update(active="activating", sub="start", started_at=stamp(timedelta(seconds=12)))
    found.extend({"title": titles.get(unit["unit"], ""), **unit} for unit in more)
    store(UNIT_KIND, *found)
    _take_on_units()
    store(
        RENDER_STATUS_KIND,
        {
            "renderer": "hq",
            "state": "read",
            "status": {
                "last_attempt": {"at": stamp(timedelta(minutes=22)), "outcome": "current"},
                "last_success": {
                    "at": stamp(timedelta(minutes=22)),
                    "rendered_at": stamp(timedelta(hours=5)),
                    "counts": {
                        "items_read": 7,
                        "connections": 7,
                        "app_variables": 4,
                        "identities": 1,
                        "signing_keys": 1,
                    },
                },
            },
        },
    )


def worker_image_missing() -> None:
    """HQ's machine as a release that stopped short leaves it: the playbook
    worker's image never pulled, so its unit failed, and the journal's mount
    never started."""

    automation = (
        {
            "unit": "severino-hq-automation.timer",
            "load": "loaded",
            "file_state": "enabled",
            "active": "active",
            "sub": "waiting",
            "activates": "severino-hq-automation.service",
            "last_trigger_at": stamp(timedelta(minutes=4)),
            "next_elapse_at": stamp(-timedelta(minutes=11)),
            "read_at": stamp(),
        },
        {
            "unit": "severino-hq-automation.service",
            "load": "loaded",
            "file_state": "static",
            "active": "failed",
            "sub": "failed",
            "result": "exit-code",
            "main_code": 1,
            "main_status": 1,
            "started_at": stamp(timedelta(minutes=4)),
            "ended_at": stamp(timedelta(minutes=4) - timedelta(seconds=2)),
            "requires": ["sysinit.target", "var-lib-severino\\x2dhq-automation.mount"],
            "status": "the automation worker's image ghcr.io/example/hq-runner@sha256:"
            + "0" * 64
            + " is not on this host: `hq-host deploy` verifies and pulls it",
            "read_at": stamp(),
        },
        {
            "unit": "var-lib-severino\\x2dhq-automation.mount",
            "load": "loaded",
            "file_state": "static",
            "active": "inactive",
            "sub": "dead",
            "read_at": stamp(),
        },
        # One run of another package's template, named for the commit it
        # applied, which failed too: its title names the commit in short.
        {
            "unit": "example-apps-pull@3a0c140475e4f1a5bbb4c472afd3d06de8b28394.service",
            "load": "loaded",
            "file_state": "static",
            "active": "failed",
            "sub": "failed",
            "result": "exit-code",
            "main_code": 1,
            "main_status": 1,
            "started_at": stamp(timedelta(minutes=9)),
            "ended_at": stamp(timedelta(minutes=9) - timedelta(seconds=5)),
            "foreign": True,
            "read_at": stamp(),
        },
    )
    units(*automation)


# The apps repository's apps whose update stands where home-automation's
# open one does not: merged and not applied, held by Renovate, and a Compose
# file HQ can't match; and the app it no longer holds, moved by hand.
MERGED_APP, HELD_APP, UNMATCHED_APP, UNHELD_APP = "immich", "jellyfin", "caddy", "portainer"
# Left to point out (``LEFT_ON_PURPOSE`` in ``__init__``): the release Renovate has yet to open.
LEFT_ON_PURPOSE = ((IMAGE_UPDATE, Kind.MACHINE.of(MACHINE), HELD_APP),)


def unlisted() -> None:
    """The open app update's new pin as a publisher that attaches no package
    list leaves it: read, with nothing a scan can check."""

    from hq.domains.control_plane.observations.public_registry import DIGEST_KIND, VULNERABILITY_KIND

    image = image_ref(next(image for name, _port, image in CONTAINERS if name == UPDATED_APP))
    pinned = f"{image.name}@{digest(image.name, OPENED[UPDATED_APP])}"
    amend(DIGEST_KIND, change={"packages": []}, digest=pinned)
    amend(VULNERABILITY_KIND, change=lambda _each: None, digest=pinned)


def deploying(state: str) -> None:
    """HQ's deploy with nothing held for its reviewer: an extension's
    pinned commit on its way at the controller's stage ``state``
    (``github_delivery.go``), or, given "", every one live."""

    run = "https://github.com/example/hq/actions/runs/4101"
    held = amend(REPOSITORY_KIND, change=lambda record: {**unheld(record), **_composed(record, state)})
    if state == "ended":
        # HQ's main fails on the run that signed nothing, as GitHub reads the run on its head.
        (hq,) = (record for record in held if record["repository"] == "example/hq")
        failed = {"name": "Deploy", "url": run, "status": "completed", "conclusion": "failure", "branch": "main"}
        named = {"connection_ref": hq["connection_ref"], "repository": hq["repository"], "sha": hq["head"]["sha"]}
        amend(WORKFLOW_RUN_KIND, {**named, **failed})
    if not state:
        return
    stage = {"running": "Deploy run 4101 is running", "ended": "Deploy run 4101 ended without deploying it"}[state]
    _behind(stage, state, run)


def _behind(stage: str, state: str, run: str) -> None:
    """An extension's pinned commit on its way at the controller's ``stage``, its ``state``, by ``run``."""

    pinned, running = hexed("pinned", "example.alpha", length=40), hexed("running", "example.alpha", length=40)
    extension = {
        "plugin": "example.alpha",
        "running": running,
        "pinned": pinned,
        "stage": stage,
        "stage_state": state,
        "run_url": run,
    }
    said = f"example.alpha: {short_commit(pinned)} is pinned, production still runs {short_commit(running)}. {stage}."
    ManagedResource.objects.filter(key="delivery", kind=delivery.KIND).update(
        status={**ManagedResource.objects.get(key="delivery").status, "production": said, "extensions": [extension]},
        conditions=[
            {
                "type": DEGRADED,
                "status": True,
                "reason": "Reported",
                "message": said,
                "since": (timezone.now() - timedelta(minutes=4)).isoformat(),
            }
        ],
    )


def _composed(record, state: str) -> dict:
    """HQ's main as its Deploy run left it: its checks failing once that
    run failed; any other repository as it is."""

    if state != "ended" or record["repository"] != "example/hq":
        return {}
    # Its log ends on the suite's teardown, and its check run's annotations say what failed.
    failure = {
        "step": "Run the composed suite",
        "error": "Process completed with exit code 1.",
        "log": ["Ran 812 tests in 41.2s", "FAILED (failures=1)", "Destroying test database for alias 'default'..."],
        "annotations": [
            {"path": "example/alpha/tests.py", "line": 12, "level": "failure", "message": "FAIL: test_routes"},
            {"path": ".github", "level": "failure", "message": "composed suite: FAILED"},
            {"path": ".github", "level": "failure", "message": "Process completed with exit code 1."},
        ],
    }
    return {
        "check_runs": check_runs(Lint="success", Test="success", Build="success", Composition="failure"),
        "failures": {"Composition": failure},
    }


def checks_failing() -> None:
    """Two repositories failing on main: one in five jobs, each saying why
    in a line of its own, as many as a reading keeps, and one in a single job
    whose cause is a long line; and an open pull request whose scan names an
    image by its digest."""

    said = "the example service answered 503 on /example/health/ and /example/ready/ in 12 of 12 tries"
    failures = {
        job: {"step": step, "error": error, "log": [error]}
        for job, step, error in (
            ("Browser", "Walk every page", f"TimeoutError: {said}"),
            ("Build", "Build the image", "error: failed to solve: process did not complete successfully"),
            ("Composition", "Run the composed suite", f"AssertionError: {said}, so no page of it was checked"),
            ("Lint", "Type-check", "error: Incompatible return value type in example/views.py"),
            ("Scan", "Scan the image", "FATAL: the vulnerability database could not be downloaded"),
        )
    }
    for repository, jobs in (("example/media-server", tuple(failures)), ("example/backups", ("Composition",))):
        change = {
            "check_runs": check_runs(**dict.fromkeys(jobs, "failure")),
            "failures": {job: failures[job] for job in jobs[:FAILURES_KEPT]},
        }
        amend(REPOSITORY_KIND, change=change, repository=repository)
    scan = failures["Scan"] | {"error": f"FATAL: example/app@{digest('example/app', '2')} was refused"}
    failed = {"check_runs": check_runs(Lint="success", Scan="failure"), "failures": {"Scan": scan}}
    amend(PULL_REQUEST_KIND, change=failed, number=43)


def rehearsal_refused() -> None:
    """HQ's deploy with nothing held for its reviewer, its newest the
    release its rehearsal refused (``rehearsals.REFUSED``)."""

    _newest(rehearsals.REFUSED)
    rehearsals.refused()


def unsigned() -> None:
    """HQ's deploy with nothing held for its reviewer, its newest the
    release whose image root's hq-host refused unsigned (``rehearsals.UNSIGNED``)."""

    _newest(rehearsals.UNSIGNED)


def _newest(release: rehearsals.Release) -> None:
    """HQ's deploy with nothing held for its reviewer, ``release`` its newest deployment."""

    deploying("")
    newest = _deployment(release)
    amend(
        REPOSITORY_KIND,
        change=lambda record: {**record, "deployments": [newest, *record["deployments"]]},
        repository="example/hq",
    )


def update_states(newer: dict[str, str]) -> None:
    """The apps repository as Renovate and its merges leave it beside the
    open update, the newer releases ``newer`` names out."""

    amend(REPOSITORY_KIND, change=lambda record: _states(record, newer), repository=f"example/{APPS}")
    named = {"connection_ref": GITHUB, "repository": f"example/{APPS}"}
    amend(PULL_REQUEST_KIND, named | resolver_update(newer))


def held_branch() -> dict:
    """Renovate's branch of the held app, waiting with no pull request, its
    image moved to the release ``NEWER`` names."""

    image = next(image_ref(image) for name, _port, image in CONTAINERS if name == HELD_APP)
    upgrade = {"file": f"compose/{HELD_APP}/compose.yaml", "image": image.name, "tag": NEWER[HELD_APP]}
    return {
        "repository": f"example/{APPS}",
        "branch": f"renovate/{HELD_APP}",
        "result": "pending",
        "pull_request": None,
        "upgrades": [{**upgrade, "update_type": "minor"}],
    }


def resolver_update(newer: dict[str, str]) -> dict:
    """The apps repository's open update of the DNS server, to the release ``newer`` names."""

    return app_update(APPS, RESOLVER_APP, 59, newer)


def source_update() -> dict:
    """Renovate's update of a module the built app's image is built from,
    checks passing: it changes the app's sources and pins no image. Returns it."""

    update = app_update(APPS, BUILT, 61, {BUILT: ""})
    files = [{"app": BUILT, "path": f"compose/{BUILT}/src/{name}"} for name in ("go.mod", "go.sum")]
    update |= {
        "title": "Update module example.com/imaging to v1.4.2",
        "mergeable_state": "behind",
        "files": files,
        "changed_files": len(files),
        "apps": [{"app": BUILT, "read": True, "images": []}],
    }
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{APPS}"} | update)
    return update


def _landed(sha: str, subject: str, parent: str, *apps: str) -> dict:
    """A commit of the apps repository's default branch that changed ``apps``."""

    return {"sha": sha, "subject": subject, "parents": [parent] if parent else [], "apps": list(apps)}


# The GitHub account its owner connected, by GitHub's number for it (``example_estate.build``), and HQ's App's.
OWN_ACCOUNT, APP_ACCOUNT = ("583231", GITHUB_LOGIN), ("1000001", UPDATER)


def landed(
    each: dict, sha: str, subject: str, *apps: str, by: tuple[str, str] = OWN_ACCOUNT, how: str = "pr_merge"
) -> dict:
    """The apps repository's record ``each`` with a commit landed on its head, by a pull request ``by`` merged
    unless ``how`` says otherwise."""

    before, (account, login) = each["head"]["sha"], by
    move = {"before": before, "after": sha, "how": how, "account": account, "login": login}
    return {
        "head": {"sha": sha},
        "pushed_at": iso(),
        "history": [_landed(sha, subject, before, *apps), *each["history"]],
        "moves": [move, *(each.get("moves") or ())],
    }


def _service(name: str, **said: Any) -> dict[str, Any]:
    """One app's service as the apps repository's Compose file declares it: the image its host runs, and what is ``said``."""

    image = next(image for each, _port, image in CONTAINERS if each == name)
    return {"path": f"compose/{name}/compose.yaml", "service": name, "image": image, **said}


# The app on its machine's network, whose port nothing but its own health check says.
DNS_SERVER = _service(HOST_NETWORK, health=f"http://127.0.0.1:{HOST_NETWORK_PORT}")


def _states(record: dict, newer: dict[str, str]) -> dict:
    ref = image_ref(next(image for name, _port, image in CONTAINERS if name == MERGED_APP))
    kept = [path for path in record["compose"] if path.split("/")[1] not in (UNMATCHED_APP, UNHELD_APP)]
    return {
        **record,
        "compose": [*kept, f"compose/{UNMATCHED_APP}/docker-compose.yml"],
        "compose_images": [
            _service(BUILT, build=True),
            DNS_SERVER,
            {
                "path": f"compose/{MERGED_APP}/compose.yaml",
                "service": MERGED_APP,
                "image": f"{ref.name}:{newer[MERGED_APP]}",
            },
        ],
    }


type GitHubAccountState = Literal["unset", "connecting", "ended", "refused"]


def github_account(owner, state: GitHubAccountState) -> None:
    """The owner's own GitHub account where it is not connected: the App
    without its client secret, a connecting not taken yet, access ended on
    GitHub, or connecting it again refused by GitHub."""

    held = LinkedAccount.objects.filter(user=owner, provider=LinkedAccount.Provider.GITHUB)
    if state in ("ended", "refused"):
        held.update(grant="")
    else:
        held.delete()
    if state == "ended":
        return
    if state == "unset":
        amend(WEBHOOK_KIND, change={"client_id": ""})
        return
    sent = {"code": "example", "verifier": "example", "redirect_uri": f"https://{HQ}/github/callback/"}
    doors.done(run_capability(CONNECT, sent, principal=web_principal(owner), idempotency_key="example-github-account"))
    if state == "refused":
        said = {"message": "GitHub refused the connection. Try again."}
        end(OperationRequest.objects.get(resource__key=account_key(owner.pk)), OperationRequest.State.FAILED, said)
