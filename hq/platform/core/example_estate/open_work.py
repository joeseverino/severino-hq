"""What the repository opted in to updates has open on GitHub: its update
pull requests and a person's, each with its head's checks, its workflows'
newest runs on each branch, and its alerts."""

from datetime import timedelta

from .names import GITHUB_LOGIN, UPDATER, hexed, iso


def open_work(name):
    """One update open with its checks passing and one failing, an alert no update answers
    yet, and a serious one no version fixes yet, which the queue leaves out."""

    url = f"https://github.com/example/{name}"
    return {
        "pull_requests": [
            {
                "number": 41,
                "title": "Update dependency example-thumbnailer to v3.2.1",
                "url": f"{url}/pull/41",
                "author": UPDATER,
                "draft": False,
                "created_at": iso(timedelta(days=3)),
                "updated_at": iso(timedelta(days=1)),
                "head": hexed("update", name, length=40),
                "branch": "renovate/example-thumbnailer-3.x",
                "labels": ["dependencies"],
                "checks": {"state": "success", "total": 4, "failing": [], "running": 0, "names": ["lint", "test"]},
            },
            {
                "number": 42,
                "title": "Update dependency example-uploader to v2",
                "url": f"{url}/pull/42",
                "author": UPDATER,
                "draft": False,
                "created_at": iso(timedelta(days=2)),
                "updated_at": iso(timedelta(days=1)),
                "head": hexed("uploader", name, length=40),
                "branch": "renovate/example-uploader-2.x",
                "labels": ["dependencies"],
                # Its lock did not move with it, as the update run said.
                "checks": {
                    "state": "failure",
                    "total": 4,
                    "failing": ["test"],
                    "running": 0,
                    "names": ["lint", "test"],
                    "failures": {
                        "test": {
                            "step": "Install tools",
                            "error": "The process '/home/runner/.local/bin/mise' failed with exit code 1",
                            "log": ["mise ERROR Failed to install example-uploader@2.0.0: not in the lockfile"],
                        }
                    },
                },
                "artifact_problem": ["mise ERROR cannot lock example-uploader: not configured in this project"],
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
                "checks": {"state": "pending", "total": 2, "failing": [], "running": 1, "names": ["lint", "test"]},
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
                "checks": {
                    "state": "failure",
                    "total": 2,
                    "failing": ["test"],
                    "running": 0,
                    "names": ["lint", "test"],
                    "failures": {
                        "test": {
                            "step": "Run tests",
                            "error": "Process completed with exit code 1.",
                            "log": ["FAILED tests/test_resize.py::test_keeps_aspect - assert 120 == 160"],
                        }
                    },
                },
                "alerts": {"code_scanning": {"high": 1}},
            },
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
                "package": "example-exif",
                "ecosystem": "pip",
                "manifest_path": "uv.lock",
                "severity": "medium",
                "first_patched_version": "1.8.2",
                "url": f"{url}/security/dependabot/7",
            },
            {
                "number": 8,
                "package": "example-tiff",
                "ecosystem": "pip",
                "manifest_path": "uv.lock",
                "severity": "high",
                "first_patched_version": None,
                "url": f"{url}/security/dependabot/8",
            },
        ],
    }
