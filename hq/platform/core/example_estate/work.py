"""HQ's own side: the repositories it reads, the units it ships, and months of
scheduled work behind it."""

from datetime import timedelta
from typing import Any

from django.utils import timezone

from hq.domains.content.content_sync import sync_content_index
from hq.domains.content.models import ContentItem
from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.observations.cloudflare import WORKER_KIND
from hq.domains.control_plane.observations.github import (
    ALLOWANCE_KIND,
    CODE_SCANNING,
    DEPENDENCY_RUN_KIND,
    IMAGES,
    INSTALLATION_KIND,
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
)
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
from hq.domains.control_plane.observations.public_registry import IMAGE_KIND
from hq.domains.control_plane.provider_adapters import github as delivery
from hq.domains.control_plane.provider_adapters.contracts import UNOFFERED
from hq.domains.control_plane.provider_adapters.github import granting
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
    unit_timers,
)
from hq.platform.application.adoption import adopt_discovered
from hq.platform.application.conditions import DEGRADED, READY
from hq.platform.application.connections.catalog import CONTROLLER_CONNECTIONS
from hq.platform.application.containers.findings import UPDATE as IMAGE_UPDATE
from hq.platform.application.freshness import cadence
from hq.platform.application.github_findings import TAKEN, UNREACHED_RULE
from hq.platform.application.host_work import read_here
from hq.platform.application.labels import short_commit
from hq.platform.application.oci_registry import RegistryPrivate
from hq.platform.application.references import Kind
from hq.platform.application.release_measures import ANONYMOUS, CPU, PEAK, UNIT_RUN, Measure, Measurement, Testbed
from hq.platform.application.release_snapshots import KeptRelease
from hq.platform.application.report_testing import refused_part
from hq.platform.application.security import internal_principal
from hq.platform.application.sweep import ADOPT
from hq.platform.core import bindings
from hq.platform.core.audit import stamped
from hq.platform.core.models import ReleaseSnapshot

from . import doors, rehearsals
from .names import (
    BUILT,
    CONTAINERS,
    GITHUB,
    GITHUB_LOGIN,
    HQ_DIGEST,
    MACHINE,
    NEWER,
    OWNER_NAME,
    SOURCES,
    UPDATER,
    back,
    digest,
    hexed,
    image_ref,
    iso,
    share,
    stamp,
)
from .open_work import open_work
from .sweep import amend, store
from .testing import as_production

# The repositories HQ's GitHub App reads, each kept the way the repo checks ask.
REPOSITORIES = ("hq", "homelab", "photo-library", "media-server", "git-server", "backups", "dotfiles")
# The repository whose dependency update and alerts are open.
UPDATED = "photo-library"
# The repository whose default branch fails a check, so the queue holds GitHub's item.
FAILING = "homelab"
# The repository each app's Compose files live in, under ``compose/<app>/``,
# and the app its open update moves to the newer release.
APPS = "homelab"
UPDATED_APP = "home-automation"
_APP = Kind.CONNECTION.of(f"{CONTROLLER_CONNECTIONS}:{MACHINE}:{GITHUB}")  # whose installation lacks a repository below
# The app whose update the apps repository holds open beside it once each app
# stands in a state of its own: the DNS server every name resolves through.
RESOLVER_APP = "adguard"
# The repositories HQ opens dependency updates for: each with an update open.
OPTED_IN = (UPDATED, APPS)
# The apps whose Compose files the apps repository holds: every container but
# HQ, which its own pipeline releases.
HELD_APPS = tuple(name for name, _port, _image in CONTAINERS if name != "hq")
# How many runs of each piece of HQ's own work on a clock to show.
RUNS = 3
# How long until the next of each.
NEXT_IN = timedelta(minutes=7)
# The states the latest run of the first scheduled kinds is left in, one each.
LIVE = (Job.State.RUNNING, Job.State.QUEUED)
CONTENT_SYNC = "content.sync"
# What the site's index says of each writeup: its description and what it uses.
DESCRIBED = {
    "why-a-control-panel": ("One place that knows every host, route and certificate.", ["Django", "Go"]),
    "photos-off-the-cloud": ("Forty thousand photos moved home, and how they stay backed up.", ["Immich"]),
    "media-server-on-the-tv": ("A media server the living room finds without a setup screen.", ["Jellyfin"]),
    "mirroring-private-git": ("A self-hosted git server that mirrors to GitHub on every push.", ["Forgejo"]),
    "tailnet-only": ("Every service reachable only over the tailnet.", ["Tailscale"]),
    "restored-backups": ("A backup counts once it has been restored.", ["restic", "Backblaze B2"]),
}
# How long a starter that waits on a file rather than a clock goes between
# starts, for spreading its last start.
_PATH_EVERY = timedelta(hours=1)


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
    found: list[dict[str, Any]] = []
    started: dict[str, timedelta] = {}
    for name in files:
        declared = _declared(name)
        title = declared.get("Description", "")
        if name.endswith((".timer", ".path")):
            service = declared.get("Unit") or f"{name.rpartition('.')[0]}.service"
            every = _every(name, declared)
            last = share(every or _PATH_EVERY, name)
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
        for name in files
        if name.endswith(".service") and name not in started
    )
    return found


def repositories():
    at = timezone.now()
    access = {
        "collaborators": [{"login": "example", "role": "admin"}],
        "token": "read",
        "token_approves_reviews": False,
        "pinning_required": True,
        "vulnerability_alerts": True,
        "security": None,
    }

    def repository(name):
        # HQ's main has moved past what production runs, to the commit its
        # deploy waits to take there.
        head = rehearsals.APPROVED.sha if name == "hq" else hexed("head", name, length=40)
        record = {
            "connection_ref": GITHUB,
            "repository": f"example/{name}",
            "url": f"https://github.com/example/{name}",
            "default_branch": "main",
            "pushed_at": iso(timedelta(days=REPOSITORIES.index(name) + 1)),
            "head": {"sha": head},
            "checks": {"state": "success", "total": 4, "failing": [], "running": 0},
            "alerts": {"dependabot": {}},
            "private": True,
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
            # Production's releases, as many as the reading keeps (``rehearsals``),
            # and the next, recorded by its run as it waits on production's reviewer.
            record["deployments"] = [_queued(), *(_deployment(release) for release in rehearsals.RELEASES)]
            record["environments"] = [
                {"name": "production", "reviewers": [GITHUB_LOGIN], "wait_minutes": 0, "branches": "protected"}
            ]
            # A deploy waiting on production's reviewer, approved on GitHub.
            record["waiting"] = [
                {
                    "id": 4100,
                    "name": "Deploy",
                    "environments": ["production"],
                    "sha": rehearsals.APPROVED.sha,
                    "created_at": iso(timedelta(minutes=20)),
                    "url": "https://github.com/example/hq/actions/runs/4100",
                }
            ]
            record["images"] = [{"name": "example/hq", "signed": [HQ_DIGEST.removeprefix("sha256:")]}]
            # Its default branch's rules, with checks its pull requests run
            # that they do not require, and the runner its deploys run on.
            required = ["lint", "test (3.13)", "test (3.14)"]
            record["rules"] = {"pull_request": True, "required_checks": required, "blocks_force_push": True}
            record["pull_request_checks"] = [*required, "CodeQL", "Analyze (python)", "browser (webkit)"]
            record["runners"] = [{"name": "docker-host-01", "status": "online", "busy": False}]
            # Its own Renovate workflow updates it, so HQ's run is not offered.
            record["runs"] = [
                {
                    "name": "Renovate",
                    "url": f"https://github.com/example/{name}/actions/runs/4090",
                    "status": "completed",
                    "conclusion": "success",
                    "event": "schedule",
                    "branch": "main",
                    "sha": head,
                    "created_at": iso(timedelta(minutes=55)),
                }
            ]
        if name == "backups":
            # It runs HQ's own workflow at HQ's main, so it leaves pinning
            # optional by design.
            record["access"]["pinning_required"] = False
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
            record["pins"] = [
                {
                    "path": ".github/workflows/checks.yml",
                    "uses": "example/hq/.github/workflows/plugin-checks.yml@main",
                    "action": "example/hq/.github/workflows/plugin-checks.yml",
                    "ref": "main",
                    "sha": "",
                }
            ]
        if name == UPDATED:
            record.update(open_work(name))
        if name == FAILING:
            # Its weekly scan failed on an older commit, and no run of it has
            # passed since.
            scan = {
                "name": "Scan",
                "url": f"https://github.com/example/{name}/actions/runs/201",
                "status": "completed",
                "conclusion": "failure",
                "event": "schedule",
                "branch": "main",
                "sha": hexed("older", name, length=40),
                "created_at": iso(timedelta(days=2)),
            }
            # Its log names the standard library release that fixes what it found.
            failure = {
                "step": "govulncheck",
                "error": "Process completed with exit code 3.",
                "log": [
                    "Vulnerability #1: GO-2026-6859",
                    "  Standard library",
                    "    Found in: net/http@go1.27.3",
                    "    Fixed in: net/http@go1.27.4",
                    "Your code is affected by 1 vulnerability from the Go standard library.",
                ],
            }
            # A check no workflow owns says why in its own output.
            denied = {
                "error": "License denied",
                "log": ["example-lib 1.2.0: GPL-3.0"],
            }
            record["checks"] = {
                "state": "failure",
                "total": 5,
                "failing": ["License", "Scan"],
                "running": 0,
                "failures": {"License": denied, "Scan": failure},
            }
            # A critical alert a released version fixes, so the queue asks for
            # it, among alerts too slight for the queue.
            record["alerts"] = {"dependabot": {"critical": 1}, "code_scanning": {"low": 2}}
            record["dependabot_alerts"] = [
                {
                    "number": 3,
                    "package": "yaml-loader",
                    "ecosystem": "pip",
                    "manifest_path": "uv.lock",
                    "severity": "critical",
                    "first_patched_version": "6.0.2",
                    "url": f"https://github.com/example/{name}/security/dependabot/3",
                }
            ]
            # Its composition failed where the public log only points at the
            # sealed failure logs, which the controller opened.
            compose = {
                "name": "Compose",
                "url": f"https://github.com/example/{name}/actions/runs/202",
                "status": "completed",
                "conclusion": "failure",
                "event": "pull_request",
                "branch": "renovate/photo-uploader-2.x",
                "sha": hexed("compose", name, length=40),
                "created_at": iso(timedelta(hours=3)),
                "jobs": [{"name": "Build HQ", "status": "completed", "conclusion": "failure"}],
                "failures": {
                    "Build HQ": {
                        "step": "Run the composed suite",
                        "error": "The admitted set does not compose. The reason is in this run's sealed failure logs.",
                        "withheld": [
                            {
                                "name": "composed-suite.log",
                                "log": [
                                    "Ran 812 tests in 41.2s",
                                    "ERROR: test_routes (example.alpha.tests.RouteTests)",
                                    "FAILED (errors=1)",
                                ],
                            }
                        ],
                    }
                },
            }
            record["runs"] = [scan, compose]
        if name == APPS:
            record["pull_requests"] = [app_update(name)]
            record["compose"] = [f"compose/{app}/compose.yaml" for app in sorted(HELD_APPS)]
            record["compose_images"] = [_built()]
            record["updater"] = UPDATER
        return record

    _store_repositories([repository(name) for name in REPOSITORIES])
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
    # The App's installation, left without the apps repository its updates need.
    store(
        INSTALLATION_KIND,
        {
            "connection_ref": GITHUB,
            "installation": 41,
            "account": "example",
            "app": "severino-hq",
            "url": "https://github.com/settings/installations/41",
            "repositories": [f"example/{name}" for name in REPOSITORIES if name != APPS],
            "permissions": granting(credential_permissions("github_app")),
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
    # Production runs what was last approved, as the deploy workflow reports it.
    deploys = {
        "repository": "example/hq",
        "workflow": delivery.COMPOSE_WORKFLOW,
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
    # A run's end the events Worker refused at each attempt, its secret out
    # of step with the App's.
    attempts = [
        {
            "guid": "6f0c2a10-0000-4000-8000-000000000001",
            "event": "workflow_run",
            "action": "completed",
            "status": "Unauthorized",
            "status_code": 401,
            "delivered_at": iso(timedelta(minutes=12 + 5 * index)),
        }
        for index in range(2)
    ]
    store(
        "github.webhook",
        {
            "connection_ref": GITHUB,
            "app": "severino-hq",
            "owner": "example",
            "events": list(TAKEN),
            "deliveries": attempts,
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
    ("forgejo", "A self-hosted lightweight software forge.", "Go", 1_900, 290),
    ("immich", "Self-hosted photo and video management.", "TypeScript", 58_400, 300),
    ("jellyfin", "The free software media system.", "C#", 39_200, 330),
    ("adguard", "Network-wide ads and trackers blocking DNS server.", "Go", 27_600, 380),
    ("nginx-proxy-manager", "Expose your services easily and securely.", "TypeScript", 25_100, 395),
    ("portainer", "Making Docker and Kubernetes management easy.", "TypeScript", 32_300, 410),
)


def _watched():
    """Each starred project's latest release: the version that runs, or the
    newer one where there is one, as the registries report them."""

    tags = {name: image_ref(image).tag for name, _port, image in CONTAINERS}
    watched = []
    for name, about, language, stars, days in STARRED:
        source = SOURCES[name]
        tag = NEWER.get(name, tags[name])
        watched.append(
            {
                "name": source.removeprefix("https://github.com/"),
                "url": source,
                "description": about,
                "language": language,
                "stars": stars,
                "starred_at": stamp(timedelta(days=days)),
                "release": {
                    "tag": tag,
                    "url": f"{source}/releases/tag/{tag}",
                    "published_at": stamp(timedelta(days=4 if name in NEWER else 20)),
                },
                "advisories": [],
            }
        )
    return watched


# The login the example estate's update run opens its pull requests as.


def posture_short():
    """The backups repository short of the rules it is held to: its workflow
    token can write and its vulnerability alerts are off."""

    def loosened(record):
        return {**record, "access": {**record["access"], "token": "write", "vulnerability_alerts": False}}

    amend(REPOSITORY_KIND, change=loosened, repository="example/backups")


def readings_aged():
    """The update run's reading past its tolerance, the hourly allowance
    failing on its last try, code scanning not offered on every repository
    but HQ's, and the events Worker's answers by route: each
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
    closed = [
        {
            "part": CODE_SCANNING.name,
            "refusal": UNOFFERED,
            # As the controller words GitHub's answer for a feature left off:
            # HQ's words, GitHub's own behind them.
            "reason": "not available on this repository (its plan or settings leave it off)",
            "detail": "Code scanning is not enabled for this repository.",
            "scope": f"example/{name}",
            "connection_ref": GITHUB,
        }
        for name in REPOSITORIES[1:]
    ]
    ProviderInventory.objects.filter(kind=REPOSITORY_KIND).update(
        refused_parts=clean_refused_parts(REPOSITORY_KIND, closed)
    )
    # The events Worker's answers refused as the controller words an answer
    # it could not decode: HQ's words, the decoder's own behind them.
    unread = refused_part(
        "answers",
        reason="Cloudflare's Analytics Engine rows could not be read",
        detail="json: cannot unmarshal string into Go struct field .0.requests of type int",
    )
    ProviderInventory.objects.filter(kind=WORKER_KIND).update(refused_parts=clean_refused_parts(WORKER_KIND, [unread]))
    late_reading("npm.proxy_host")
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
    store(REPOSITORY_KIND, *records)
    store(PULL_REQUEST_KIND, *pulls)
    store(WORKFLOW_RUN_KIND, *runs)


def app_update(name, app=UPDATED_APP, number=58, newer=NEWER):
    """Renovate's update of ``app``'s pin to the release ``newer`` names,
    checks passing, as GitHub lists the pull request and the reading loads
    its Compose file at base and head."""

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
        "checks": {"state": "success", "total": 2, "failing": [], "running": 0, "names": ["validate", "scan"]},
        "check_runs": [
            check_run("validate", "success", timedelta(hours=4), seconds=58),
            check_run("scan", "success", timedelta(hours=4), seconds=131),
        ],
        "files": [
            {
                "path": f"compose/{app}/compose.yaml",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "app": app,
            }
        ],
        "changed_files": 1,
        "apps": [
            {
                "app": app,
                "read": True,
                "images": [{"service": app, "before": f"{image}@{digest(ref.name, ref.tag)}", "after": after}],
            }
        ],
    }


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
    """Each piece of scheduled work, done on time and done well, a few times over.
    The latest content sync found the site's index describing each writeup."""

    clocked = [(work, every) for work in outbound_work.host_work() if (every := work.every) is not None]
    for declared, every in clocked:
        for run in range(RUNS, 0, -1):
            work = _described if declared.name == CONTENT_SYNC and run == 1 else _nothing
            _ran(declared, every * run - NEXT_IN, work)
    _looked_up()
    # A timer's run under way and one waiting its turn, so a page draws work in both states.
    now = timezone.now()
    for (declared, _every_run), state in zip(clocked, LIVE, strict=False):
        running = state == Job.State.RUNNING
        Job.objects.create(
            kind=declared.name,
            label=declared.label,
            actor=runner.SCHEDULER,
            request={outbound_work.SUBJECT_FIELD: ""},
            state=state,
            started_at=now if running else None,
            heartbeat_at=now if running else None,
        )


def _looked_up():
    """What the last registry refresh read, each due again when the next is."""

    public_registry.list_subjects()
    reading_due.declare(read_here())
    for kind, every in read_here().items():
        taken = reading_due.take(kind, every, 1000, timezone.now() - timedelta(days=1) + NEXT_IN)
        reading_due.stored(taken, taken.subjects)


def _nothing(_progress):
    return {}


def _described(_progress):
    """The site's index, each writeup now with its description and what it uses."""

    return sync_content_index(
        {
            "items": [
                {
                    "slug": item.slug,
                    "title": item.title,
                    "url": item.published_url,
                    "published_at": published.isoformat(),
                    "description": DESCRIBED[item.slug][0],
                    "technologies": DESCRIBED[item.slug][1],
                }
                for item in ContentItem.objects.filter(slug__in=DESCRIBED).order_by("published_at")
                if (published := item.published_at) is not None
            ]
        }
    )


def _ran(declared, ago, work):
    """One run the scheduler asked for, ended through the runner so its row in
    the log is the one a real run writes, and every row its work wrote beneath
    it, dated to when it finished."""

    finished = timezone.now() - ago
    with stamped(lambda *_: {"created_at": finished}):
        job = runner.run(
            declared.name,
            declared.label,
            work,
            actor=runner.SCHEDULER,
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


def approved() -> dict:
    """The deploy that waited on production's reviewer (``rehearsals.APPROVED``),
    approved and live with every check passing, as GitHub records it, and what
    HQ read of itself once it had run ``SETTLE``."""

    hq = internal_principal(doors.CONTROLLER)
    with doors.controller("sweep"), bindings.audit_operation(operation=release_snapshots.TAKE, principal=hq):
        release_snapshots.keep(rehearsals.APPROVED.sha, _readings(rehearsals.APPROVED, 0))
    return {**_deployment(rehearsals.APPROVED), "state": "success"}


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
                release_snapshots.keep(release.sha, _readings(release, at))
        for at in range(len(rehearsals.MEASURED_ON_THE_MAC)):
            release_snapshots.keep(*rehearsals.reported(at))


def _readings(release: rehearsals.Release, at: int) -> KeptRelease:
    """What ``release``'s rehearsal measured, and what HQ read of itself once
    its container had run ``SETTLE``, where it ran that long."""

    def production(measure: Measure, value: float, subject: str = "") -> Measurement:
        return Measurement(measure=measure.name, subject=subject, value=value, testbed=Testbed.PRODUCTION)

    live = (
        production(ANONYMOUS, release.memory_mb * 1_048_576),
        production(PEAK, (release.memory_mb + 24) * 1_048_576),
        production(CPU, 0.015 + at % 3 * 0.003),
        production(UNIT_RUN, 2 + at % 2, GLANCE_UNIT),
        production(UNIT_RUN, 3, DRIFT_UNIT),
    )
    return KeptRelease(
        went_live_at=timezone.now() - rehearsals.ended(release),
        subject=release.subject,
        failed=release.failed,
        measurements=(
            *release_snapshots.rehearsed(HostRehearsalRecord.model_validate(rehearsals.rehearsal(release))),
            *(live if release.read_live else ()),
        ),
    )


def hq_as_run() -> None:
    """HQ as production runs it: on the host's network, its image private as a
    composition carrying private packages is (its registry refuses an
    anonymous read and the GitHub App's token alike, so no signature on it is
    read, and its repository's images part is refused as the controller
    reports that limit)."""

    image = image_ref(next(image for name, _port, image in CONTAINERS if name == "hq"))
    refused = str(RegistryPrivate.of(image))
    amend(
        IMAGE_KIND,
        change=lambda record: {"image": record["image"], "unread": refused, "read_at": record["read_at"]},
        image=image.name,
    )
    amend(REPOSITORY_KIND, change={"images": []}, repository="example/hq")
    private = refused_part(
        IMAGES.name,
        refusal=UNOFFERED,
        reason="GitHub's registry takes no app token for a private image",
        scope=f"example/hq:{image.repository}",
        connection_ref=GITHUB,
    )
    row = ProviderInventory.objects.get(kind=REPOSITORY_KIND)
    row.refused_parts = clean_refused_parts(REPOSITORY_KIND, [*row.refused_parts, private])
    row.save(update_fields=["refused_parts"])
    amend(CONTAINER_KIND, change={"network_mode": "host"}, name="hq")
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


def approved_late() -> None:
    """HQ's next release (``rehearsals.APPROVED``) approved after waiting on
    its reviewer longer than a deploy may run: the repository's read still
    holds its run waiting and its release queued, and GitHub's
    deployment_status event since says its deploy began. Its rehearsal passed."""

    recorded, read = timedelta(minutes=50), timedelta(minutes=4)

    def waited(record):
        runs = [{**run, "created_at": iso(recorded + timedelta(minutes=1))} for run in record["waiting"]]
        queued, *before = record["deployments"]
        held = {**queued, "created_at": iso(recorded), "state_at": iso(recorded)}
        return {**record, "waiting": runs, "deployments": [held, *before], "read_at": iso(read)}

    amend(REPOSITORY_KIND, change=waited, repository="example/hq")
    rehearsals.passed_next()
    began = {**deploy_outcomes.standings()[deploy_outcomes.DEPLOYING], "url": _queued()["url"]}
    inbound_testing.told(
        "example/hq",
        "deployment_status.created",
        rehearsals.APPROVED.sha,
        {**began, "image": rehearsals.APPROVED.image},
        at=timezone.now() - timedelta(minutes=3),
        asking=True,
    )


def units(*more: dict):
    """systemd's word on each unit HQ ships and on a service it keeps
    restarting, then on ``more``, and the last credentials render."""

    # ``more`` stands in for the shipped unit of its name, titled as it is.
    shipped = _shipped()
    titles = {unit["unit"]: unit["title"] for unit in shipped}
    found = [unit for unit in shipped if unit["unit"] not in {each["unit"] for each in more}]
    # The controller's own pass reads the units, so it reads as running: its
    # start is this pass's, its end and result the pass's before.
    controller = next(unit for unit in found if unit["unit"] == CONTROLLER_UNIT)
    controller.update(active="activating", sub="start", started_at=stamp(timedelta(seconds=12)))
    found.extend({"title": titles.get(unit["unit"], ""), **unit} for unit in more)
    # A service HQ does not ship that systemd has kept restarting for days,
    # read beside HQ's own units because it restarts.
    looping = {
        "unit": "example-upload.service",
        "title": "Example log upload",
        "load": "loaded",
        "file_state": "enabled",
        "active": "activating",
        "sub": "auto-restart",
        "result": "exit-code",
        "main_code": 1,
        "main_status": 1,
        "restarts": 8641,
        "active_at": stamp(timedelta(seconds=40)),
        "ended_at": stamp(timedelta(seconds=10)),
        "foreign": True,
        "read_at": stamp(),
    }
    store(UNIT_KIND, *found, looping)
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
MERGED_APP, HELD_APP, UNMATCHED_APP, UNHELD_APP = "immich", "jellyfin", "nginx-proxy-manager", "portainer"
# Left to point out once the estate is settled (``LEFT_ON_PURPOSE`` in
# ``__init__``): the repository the installation leaves out, and the release
# Renovate has yet to open.
LEFT_ON_PURPOSE = (
    (UNREACHED_RULE, _APP, f"example/{APPS}"),
    (IMAGE_UPDATE, Kind.MACHINE.of(MACHINE), HELD_APP),
)


def unlisted() -> None:
    """The open app update's new pin as a publisher that attaches no package
    list leaves it: read, with nothing a scan can check."""

    from hq.domains.control_plane.observations.public_registry import DIGEST_KIND, VULNERABILITY_KIND

    image = image_ref(next(image for name, _port, image in CONTAINERS if name == UPDATED_APP))
    pinned = f"{image.name}@{digest(image.name, NEWER[UPDATED_APP])}"
    amend(DIGEST_KIND, change={"packages": []}, digest=pinned)
    amend(VULNERABILITY_KIND, change=lambda _each: None, digest=pinned)


def deploying(state: str) -> None:
    """HQ's deploy with nothing held for its reviewer: an extension's
    admission on its way at the controller's stage ``state``
    (``github_delivery.go``), or, given "", every admission live."""

    run = "https://github.com/example/hq/actions/runs/4101"
    held = amend(REPOSITORY_KIND, change=lambda record: {**unheld(record), **_composed(record, state)})
    if state == "failed":
        # HQ's main fails on the composing run, as GitHub reads the run on its head.
        (hq,) = (record for record in held if record["repository"] == "example/hq")
        failed = {"name": "Compose", "url": run, "status": "completed", "conclusion": "failure", "branch": "main"}
        named = {"connection_ref": hq["connection_ref"], "repository": hq["repository"], "sha": hq["head"]["sha"]}
        amend(WORKFLOW_RUN_KIND, {**named, **failed})
    if not state:
        return
    stage = {"running": "Compose run 4101 is running", "failed": "Compose run 4101 failed"}[state]
    admitted, running = hexed("admitted", "example.alpha", length=40), hexed("running", "example.alpha", length=40)
    extension = {
        "plugin": "example.alpha",
        "running": running,
        "admitted": admitted,
        "stage": stage,
        "stage_state": state,
        "run_url": run,
    }
    said = (
        f"example.alpha: {short_commit(admitted)} is approved, production still runs {short_commit(running)}. {stage}."
    )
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
    """HQ's main as its composing run left it: its checks failing once that
    run failed; any other repository as it is."""

    if state != "failed" or record["repository"] != "example/hq":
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
        "checks": {
            "state": "failure",
            "total": 4,
            "failing": ["Compose"],
            "running": 0,
            "failures": {"Compose": failure},
        }
    }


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
        "upgrades": [{**upgrade, "update_type": "patch"}],
    }


def resolver_update(newer: dict[str, str]) -> dict:
    """The apps repository's open update of the DNS server, to the release ``newer`` names."""

    return app_update(APPS, RESOLVER_APP, 59, newer)


def source_update() -> dict:
    """Renovate's update of a module the built app's image is built from,
    checks passing: it changes the app's sources and pins no image. Returns it."""

    update = app_update(APPS, BUILT, 61, {BUILT: ""})
    module = {"status": "modified", "additions": 1, "deletions": 1, "app": BUILT}
    files = [{**module, "path": f"compose/{BUILT}/src/{name}"} for name in ("go.mod", "go.sum")]
    update |= {
        "title": "Update module example.com/imaging to v1.4.2",
        "files": files,
        "changed_files": len(files),
        "apps": [{"app": BUILT, "read": True, "images": []}],
    }
    amend(PULL_REQUEST_KIND, {"connection_ref": GITHUB, "repository": f"example/{APPS}"} | update)
    return update


def _built() -> dict:
    """The service of the apps repository whose image its host builds."""

    image = next(image for name, _port, image in CONTAINERS if name == BUILT)
    return {"path": f"compose/{BUILT}/compose.yaml", "service": BUILT, "image": image, "build": True}


def _states(record: dict, newer: dict[str, str]) -> dict:
    ref = image_ref(next(image for name, _port, image in CONTAINERS if name == MERGED_APP))
    kept = [path for path in record["compose"] if path.split("/")[1] not in (UNMATCHED_APP, UNHELD_APP)]
    return {
        **record,
        "compose": [*kept, f"compose/{UNMATCHED_APP}/docker-compose.yml"],
        "compose_images": [
            _built(),
            {
                "path": f"compose/{MERGED_APP}/compose.yaml",
                "service": MERGED_APP,
                "image": f"{ref.name}:{newer[MERGED_APP]}",
            },
        ],
    }
