"""What the repository opted in to updates has open on GitHub: a person's
draft with its head's checks, and its workflows' newest runs."""

from datetime import timedelta

from hq.platform.application.github_estate_testing import check_runs

from .names import GITHUB_LOGIN, hexed, iso


def everyday(name):
    """The owner's draft open with its checks passing, and each workflow's newest run passing."""

    url = f"https://github.com/example/{name}"
    head = hexed("head", name, length=40)
    return {
        "pull_requests": [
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
                "check_runs": check_runs(lint="success", test="success"),
            },
        ],
        "runs": [
            {
                "name": workflow,
                "url": f"{url}/actions/runs/{run}",
                "status": "completed",
                "conclusion": "success",
                "branch": "main",
                "sha": head,
                "created_at": iso(ago),
            }
            for workflow, run, ago in (("CI", 101, timedelta(days=3)), ("Nightly checks", 99, timedelta(hours=9)))
        ],
    }
