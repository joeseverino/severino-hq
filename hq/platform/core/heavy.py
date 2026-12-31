"""Where the environment sets ``HQ_HEAVY=github``, as a small machine's
mise.local.toml does, a run that would keep every core for minutes stops before
it begins, since GitHub runs it on the push. Anywhere else it runs.

A test is heavy by its tag, ``heavy``, beside the test: one that takes a CI
runner two minutes or more. The test runner stops on what it has loaded, so a
walk an import dragged in counts as one that was named. A task that starts
several gates, or one Django's runner does not run, is stopped by
``python -m hq.platform.core.heavy <what it runs>`` before its first.
"""

import os
import sys

TAG = "heavy"
# Set to 1 for the runs a task starts, by a task given --yes.
ASKED = "HQ_RUN_HEAVY"


def refuse(what: str, by: str = "GitHub") -> None:
    """Exit 2 with one line where heavy runs are GitHub's, unless this one was asked for with ``--yes``."""

    if os.environ.get("HQ_HEAVY") != "github" or os.environ.get(ASKED) == "1":
        return
    print(f"Not started: {by} runs {what} on the push.", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    refuse(" ".join(sys.argv[1:]))
