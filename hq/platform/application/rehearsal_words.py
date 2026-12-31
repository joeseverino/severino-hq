"""What each check of a release's rehearsal is called and found, in words, for
HQ's Rehearsal step. The checks are ``RehearsalCheckName``'s
(``observations/host.py``), and what each finds is what
``controller/host/rehearse.go`` says of it."""

from __future__ import annotations

from collections.abc import Mapping

# Each check's title.
CHECKS: Mapping[str, str] = {
    "env": "Host settings",
    "copy": "Copy of production's data",
    "migrate": "Database migration",
    "ready": "HQ's start",
    "socket": "Controller's socket",
    "integrity": "Database integrity",
    "stored": "Stored values",
    "jobs": "Scheduled jobs",
    "memory": "Memory limit",
    "pages": "Pages",
    "live": "Live HQ",
    "sandbox": "Host services",
}
# What approving a release that failed its rehearsal comes to.
REFUSAL = "The deploy repeats this check and stops if it fails."
# What a check found, where its outcome's own words do not say it.
_FOUND = {
    "ok": "Passed",
    "host-config": "The release cannot read host.json",
    "no-operator": "Skipped: no user to sign in as",
    "timeout": "Ran out of time",
}


def found(outcome: str) -> str:
    """What a check found, in words: ``ok,7`` is "Passed in 7 seconds"."""

    state = outcome.partition(",")[0]
    word = _FOUND.get(state) or state[:1].upper() + state[1:].replace("-", " ")
    took = lasted(outcome)
    return f"{word} {'in' if state == 'ok' else 'after'} {took}" if took else word


def lasted(outcome: str) -> str:
    """How long a check that is timed took: "7 seconds", or "" for any other."""

    # A release may have said more after them, as one that ended before this does.
    seconds = outcome.partition(",")[2].partition(",")[0]
    return f"{seconds} second{'' if seconds == '1' else 's'}" if seconds else ""
