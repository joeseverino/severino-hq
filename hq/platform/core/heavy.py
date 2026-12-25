"""A run that would keep every core of a development machine for minutes
stops before it begins, since GitHub runs it on the push.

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


def refuse(what: str) -> None:
    """Exit 2 with one line, unless this is CI or the run was asked for with ``--yes``."""

    environ = os.environ
    if environ.get("CI") == "true" or environ.get(ASKED) == "1" or environ.get("usage_yes") == "true":
        return
    print(f"Not started: this would run {what}. GitHub runs it on the push; --yes runs it here.", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    refuse(" ".join(sys.argv[1:]))
