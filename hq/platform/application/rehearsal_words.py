"""What each check of a release's rehearsal is called and found, in words: the
one wording HQ's Rehearsal step and the Deploy run's summary share.

Plain standard library, for the pipeline jobs that set up no toolchain
(``tools.pipeline.production``). The checks are ``RehearsalCheckName``'s
(``observations/host.py``), and what each finds is what
``controller/host/rehearse.go`` says of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple


class Check(NamedTuple):
    """One check: its title, and what its failure means."""

    title: str
    failure: str


CHECKS: Mapping[str, Check] = {
    "sandbox": Check("Host services", "A program the release runs on the host did not start in its sandbox."),
    "env": Check("Host settings", "The release cannot read host.json."),
    "copy": Check("Copy of production's data", "The database was not copied, so the checks that need it did not run."),
    "migrate": Check("Database migration", "The copy was not migrated, so the checks that need it did not run."),
    "ready": Check("HQ's start", "HQ did not start on the migrated copy, so the checks that need it did not run."),
    "socket": Check("Controller's socket", "The socket the controller reaches HQ through was not there."),
    "integrity": Check("Database integrity", "The migrated copy is damaged, or was not read."),
    "stored": Check("Stored values", "The release cannot read a value production holds, or the check did not finish."),
    "jobs": Check("Scheduled jobs", "A scheduled job failed, or HQ ran one it does not declare."),
    "memory": Check("Memory limit", "HQ was killed for the memory it used, or that was not read."),
    "plan": Check("Provider connections", "The release's controller did not finish its check of the connections."),
    "pages": Check("Pages", "A page answered with an error, or none was read."),
    "live": Check("Live HQ", "Production's HQ restarted during the rehearsal."),
}
# What a failure means by what the check found, where its ``Check`` says otherwise. Before the approval the
# release installed runs the check, by its own reading of what the new one ships.
APART: Mapping[tuple[str, str], str] = {
    ("env", "unread"): (
        "The installed release ran this check and could not read what the new one ships. "
        "The deploy runs it with the new release's own code."
    ),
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
    """What a check found, in words: ``ok,7,overlap=yes`` is "Passed in 7 seconds"."""

    state = outcome.partition(",")[0]
    word = _FOUND.get(state) or state[:1].upper() + state[1:].replace("-", " ")
    took = lasted(outcome)
    return f"{word} {'in' if state == 'ok' else 'after'} {took}" if took else word


def lasted(outcome: str) -> str:
    """How long a check that is timed took: "7 seconds", or "" for any other."""

    seconds = outcome.partition(",")[2].partition(",")[0]
    return f"{seconds} second{'' if seconds == '1' else 's'}" if seconds else ""


def overlap(outcome: str) -> str:
    """What the migration said of the live HQ serving through it: "yes",
    "no:" and why, "unread", or "" where it said nothing."""

    return outcome.partition(",overlap=")[2]
