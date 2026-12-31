"""The work the example estate never holds, planted on it for the crowded set
(``crowding.crowd``): repositories with updates, alerts and failed checks,
releases that ended each way, runs in every state, requests HQ failed, and
records left unfiled."""

import struct
import zlib
from datetime import timedelta

from django.utils import timezone

from hq.domains.assets.models import Asset
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND, WORKFLOW_RUN_KIND
from hq.domains.jobs import runner
from hq.domains.jobs.models import Job
from hq.platform.application import outbound_work
from hq.platform.application.github_estate_testing import check_runs
from hq.platform.application.releases import UNTRIED
from hq.platform.core.example_estate import automation, failures, records, work
from hq.platform.core.example_estate.names import GITHUB, GITHUB_LOGIN, UPDATER, ZONE, hexed, iso
from hq.platform.core.example_estate.sweep import amend

# The repository opted in to updates, and the one whose default branch fails.
UPDATED, FAILING = "photo-library", "homelab"
# How each release before the running one ended, newest first; one not named went live.
ENDED = ("not-deployed", UNTRIED)
# One failure raised twice while the running release is live, and one posted.
_MISSING = "def view():\n    return nodes()['nas-01']\n\ndef nodes():\n    return {}\n"
FAILED = (
    ("get", "/infrastructure/topology/", timedelta(hours=2), _MISSING),
    ("get", "/infrastructure/topology/", timedelta(hours=5), _MISSING),
    (
        "post",
        f"/domains/{ZONE}/mail/",
        timedelta(days=1),
        "def view():\n    raise RuntimeError('The example provider answered 502' + ', an upstream it did not name closed the connection' * 8)\n",
    ),
)
# Gear handed down with no cost written, so the notification item for it names
# several, each a button, and holds more than its line shows.
HANDED_DOWN = (
    (300, "8-port gigabit switch <attic>", "networking"),
    (240, "SSD enclosure", "server_hardware"),
    (180, "USB microphone", "camera_audio"),
)
# A bill whose receipt was photographed and not yet filed against it, so the
# receipt's match page offers the expense of its amount.
UNFILED = (4, "APC <outlet>", "Replacement UPS battery", "hardware", "54.99", 80)


def planted(owner) -> None:
    """All of it, on the estate ``owner`` owns."""

    _holds(UPDATED, open_work(UPDATED))
    _holds(FAILING, failing(FAILING))
    amend(REPOSITORY_KIND, change=published, repository="example/dotfiles")
    _releases()
    automation.unsettled(owner)
    _jobs()
    failures.raised(owner, FAILED)
    today = timezone.localdate()
    for days, name, category in HANDED_DOWN:
        Asset.objects.create(item_name=name, category=category, purchase_date=today - timedelta(days=days))
    records.receipt(records.expense(*UNFILED), _photographed(60, 80), "png", "image/png")


def _photographed(width, height):
    """A slip of paper photographed, a line of print every eighth row, as a
    grayscale PNG written here so the repository holds no binary for it."""

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    paper, ink = b"\xff", b"\x60"
    rows = b"".join(
        b"\0" + ((ink * (width // 2)).center(width, paper) if row % 8 == 4 and 4 < row < height - 8 else paper * width)
        for row in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _releases() -> None:
    """The next release waiting on production's reviewer, and those before the
    running one ended each way (``ENDED``)."""

    work.awaiting_deploy()

    def ended(record: dict) -> dict:
        waiting, running, *before = record["deployments"]
        changed = [{**each, "outcome": how, "state": "failure"} for each, how in zip(before, ENDED, strict=False)]
        return {**record, "deployments": [waiting, running, *changed, *before[len(ENDED) :]]}

    amend(REPOSITORY_KIND, change=ended, repository="example/hq")


def _jobs() -> None:
    """A schedule's run under way and one waiting its turn."""

    now = timezone.now()
    clocked = [declared for declared in outbound_work.host_work() if declared.every is not None]
    for declared, state in zip(clocked, (Job.State.RUNNING, Job.State.QUEUED), strict=False):
        at = now if state == Job.State.RUNNING else None
        Job.objects.create(
            kind=declared.name,
            label=declared.label,
            actor=runner.SCHEDULER,
            request={outbound_work.SUBJECT_FIELD: ""},
            state=state,
            started_at=at,
            heartbeat_at=at,
        )


def _holds(name: str, held: dict) -> None:
    """The repository ``name`` holding ``held``, its pull requests and runs in the readings of their own."""

    named = {"connection_ref": GITHUB, "repository": f"example/{name}"}
    for part, kind in (("pull_requests", PULL_REQUEST_KIND), ("runs", WORKFLOW_RUN_KIND)):
        if part in held:
            amend(kind, *({**named, **each} for each in held.pop(part)), change=lambda _each: None, **named)
    amend(REPOSITORY_KIND, change=held, **named)


def published(record: dict) -> dict:
    """``record`` as a public repository's, which GitHub gives more features
    and the standard judges by more checks, each of them met."""

    features = {
        "dependabot_security_updates": "disabled",
        "secret_scanning": "enabled",
        "secret_scanning_push_protection": "enabled",
        "secret_scanning_validity_checks": "enabled",
    }
    return {
        **record,
        "private": False,
        "access": {**record["access"], "visibility": "public", "allowed_actions": "local_only", "security": features},
        "rules": {"pull_request": True, "blocks_force_push": True, "blocks_deletion": True},
        "alerts": {"dependabot": {}, "code_scanning": {}},
    }


def failing(name: str) -> dict:
    """What GitHub holds of ``name``: its default branch's checks failed, an
    alert a released version fixes, and a pull request's composition failed."""

    failed: dict = {}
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
    passed = dict.fromkeys(("Lint", "Test", "Build"), "success")
    failed["check_runs"] = check_runs(**passed, License="failure", Scan="failure")
    failed["failures"] = {"License": denied, "Scan": failure}
    # A critical alert a released version fixes, so Notifications asks for
    # it, among alerts too slight for Notifications.
    failed["alerts"] = {"dependabot": {"critical": 1}, "code_scanning": {"low": 2}}
    failed["dependabot_alerts"] = [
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
                "error": "The pinned extensions do not compose. The reason is in this run's sealed failure logs.",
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
    failed["runs"] = [scan, compose]
    return failed


def open_work(name):
    """One update open with its checks passing and one failing, an alert no update answers
    yet, and a serious one no version fixes yet, which Notifications leaves out."""

    url = f"https://github.com/example/{name}"
    return {
        "pull_requests": [
            {
                "number": 41,
                "title": "Update dependency thumbnailer to v3.2.1",
                "url": f"{url}/pull/41",
                "author": UPDATER,
                "draft": False,
                "created_at": iso(timedelta(days=3)),
                "updated_at": iso(timedelta(days=1)),
                "head": hexed("update", name, length=40),
                "branch": "renovate/thumbnailer-3.x",
                "base_branch": "main",
                "mergeable_state": "dirty",
                "labels": ["dependencies"],
                "check_runs": check_runs(lint="success", test="success"),
            },
            {
                "number": 42,
                "title": "Update dependency photo-uploader to v2",
                "url": f"{url}/pull/42",
                "author": UPDATER,
                "draft": False,
                "created_at": iso(timedelta(days=2)),
                "updated_at": iso(timedelta(days=1)),
                "head": hexed("uploader", name, length=40),
                "branch": "renovate/photo-uploader-2.x",
                "labels": ["dependencies"],
                # Its lock did not move with it, as the update run said.
                "check_runs": check_runs(lint="success", test="failure"),
                "failures": {
                    "test": {
                        "step": "Install tools",
                        "error": "The process '/home/runner/.local/bin/mise' failed with exit code 1",
                        "log": ["mise ERROR Failed to install photo-uploader@2.0.0: not in the lockfile"],
                    }
                },
                "artifact_problem": ["mise ERROR cannot lock photo-uploader: not configured in this project"],
            },
            {
                "number": 43,
                "title": "Read the thumbnail size from the library's settings",
                "url": f"{url}/pull/43",
                "author": GITHUB_LOGIN,
                "draft": True,
                "created_at": iso(timedelta(days=2)),
                "updated_at": iso(timedelta(hours=6)),
                "head": hexed("draft", name, length=40),
                "branch": "thumbnail-size",
                "labels": [],
                "check_runs": check_runs(lint="success", test=""),
            },
            {
                "number": 44,
                "title": "Resize thumbnails on upload",
                "url": f"{url}/pull/44",
                "author": GITHUB_LOGIN,
                "draft": False,
                "created_at": iso(timedelta(hours=5)),
                "updated_at": iso(timedelta(hours=1)),
                "head": hexed("resize", name, length=40),
                "branch": "resize-on-upload",
                "labels": [],
                "mergeable_state": "blocked",
                "check_runs": check_runs(lint="success", test="failure"),
                "failures": {
                    "test": {
                        "step": "Run tests",
                        "error": "Process completed with exit code 1.",
                        "log": ["FAILED tests/test_resize.py::test_keeps_aspect - assert 120 == 160"],
                    }
                },
                "alerts": {"code_scanning": {"high": 1}},
            },
            # One for each other wait GitHub answers, a word HQ has none for among them.
            *(
                {
                    "number": 45 + at,
                    "title": f"Sort albums by {by}",
                    "url": f"{url}/pull/{45 + at}",
                    "author": GITHUB_LOGIN,
                    "updated_at": iso(timedelta(days=at + 1)),
                    "head": hexed("sort", name, by, length=40),
                    "branch": f"sort-by-{by}",
                    "base_branch": "main",
                    "mergeable_state": merge,
                    "review_state": review,
                    "check_runs": check_runs(lint="success", test="success"),
                }
                for at, (by, merge, review) in enumerate(
                    (
                        ("date", "dirty", "review_required"),
                        ("place", "blocked", "changes_requested"),
                        ("size", "blocked", "approved"),
                        ("name", "merge_queue_full", ""),
                    )
                )
            ),
        ],
        # Each workflow's newest run: the default branch's build passing, a
        # release still going, and a nightly check that passed on an older commit.
        "runs": [
            {
                "name": "CI",
                "url": f"{url}/actions/runs/101",
                "status": "completed",
                "conclusion": "success",
                "branch": "main",
                "sha": hexed("head", name, length=40),
                "created_at": iso(timedelta(days=4)),
            },
            {
                "name": "Release",
                "url": f"{url}/actions/runs/102",
                "status": "in_progress",
                "conclusion": "",
                "branch": "main",
                "sha": hexed("head", name, length=40),
                "created_at": iso(timedelta(minutes=20)),
            },
            {
                "name": "Nightly checks",
                "url": f"{url}/actions/runs/99",
                "status": "completed",
                "conclusion": "success",
                "branch": "main",
                "sha": hexed("older", name, length=40),
                "created_at": iso(timedelta(days=5)),
            },
            # A branch pushed with no pull request yet, its docs failing to build.
            {
                "name": "Docs",
                "url": f"{url}/actions/runs/103",
                "status": "completed",
                "conclusion": "failure",
                "branch": "faster-index",
                "sha": hexed("index", name, length=40),
                "created_at": iso(timedelta(hours=2)),
                "jobs": [{"name": "build", "status": "completed", "conclusion": "failure"}],
                "failures": {
                    "build": {
                        "step": "Build the site",
                        "error": "Process completed with exit code 1.",
                        "log": ["ERROR: docs/indexing.md links to a page that does not exist: tuning.md"],
                    }
                },
            },
        ],
        "alerts": {"dependabot": {"high": 1, "medium": 1}},
        "dependabot_alerts": [
            {
                "number": 7,
                "package": "exif-reader",
                "ecosystem": "pip",
                "manifest_path": "uv.lock",
                "severity": "medium",
                "first_patched_version": "1.8.2",
                "url": f"{url}/security/dependabot/7",
            },
            {
                "number": 8,
                "package": "tiff-decode",
                "ecosystem": "pip",
                "manifest_path": "uv.lock",
                "severity": "high",
                "first_patched_version": None,
                "url": f"{url}/security/dependabot/8",
            },
        ],
    }
