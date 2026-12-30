"""A declared workflow's steps as ``{% steps of=... %}`` draws them: under way
with its checks folded, a check failing that opens its fold and names it, one that ran to
its end with a part that failed, one whose merge GitHub refused, one whose
person's step is held by its checks, one whose person's step stopped,
saying why, and one whose person's step folds its parts."""

from dataclasses import replace
from datetime import timedelta
from functools import partial

from django.utils import timezone

from hq.platform.core.template_parts import Example
lazy from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
lazy from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.platform.application.asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
lazy from hq.platform.application.sequence_steps import PERSON, Sequence, Step

_PULL = "https://github.com/example/apps/pull/58"
_DEPLOYMENTS = "https://github.com/example/apps/deployments/example-host"
_KEY = "app_update:example/apps#58"
_DRAWN = '{% section "Example update" %}{% steps of=sequence %}{% endsection %}'


def _waiting(*titles: str) -> tuple[Step, ...]:
    return tuple(Step(title, Standing(IDLE), by=HOST) for title in titles)


_AFTER = ("Merge",)
_LATER = ("Apply", "Health check")


def _check(name: str, state: str, word: str, note: str) -> Step:
    url = f"https://github.com/example/apps/actions/runs/{len(name)}"
    return Step(name, Standing(state, note, word=word, url=url), by=GITHUB)


def _opened() -> Step:
    opened = timezone.now() - timedelta(minutes=20)
    return Step("Pull request", Standing(DONE, "#58", word="Opened", url=_PULL, ended=opened), by=GITHUB)


def _checking(*checks: Step) -> dict[str, Sequence]:
    passed = f"{sum(check.done for check in checks)} of {len(checks)} passed"
    failed = next((check for check in checks if check.standing.state == FAILED), None)
    # A failure names its check once; the check's own line leads to its run.
    standing = (
        Standing(FAILED, word=f"Failed at {failed.title}") if failed else Standing(RUNNING, passed, word="Running")
    )
    steps = (
        _opened(),
        Step("Checks", standing, checks, by=GITHUB),
        Step("Change approval", Standing(IDLE), by=PERSON),
        *_waiting(*_AFTER, *_LATER),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


def _under_way() -> dict[str, Sequence]:
    """Its checks running, folded, drawn
    again alone as the estate's records commit."""

    drawn = _checking(
        _check("validate", DONE, "Passed", "58 s"),
        _check("scan", RUNNING, "Running", "since 1 minute ago"),
        _check("example-integration-suite-with-a-long-name", QUEUED, "Queued", ""),
    )
    return {"sequence": replace(drawn["sequence"], follows="estate")}


def _failing() -> dict[str, Sequence]:
    """A check failing, which opens its fold by itself."""

    return _checking(_check("validate", DONE, "Passed", "58 s"), _check("scan", FAILED, "Failed", "1 min 12 s"))


def _ended() -> dict[str, Sequence]:
    """Every step taken, its apply ended with its deployment on GitHub, and one
    app's health check failing after it."""

    since = timezone.now() - timedelta(minutes=4)
    passed = (_check("validate", DONE, "Passed", "58 s"), _check("scan", DONE, "Passed", "1 min 12 s"))
    apps = (
        Step("example-app", Standing(DONE, word="Healthy", ended=timezone.now()), by=HOST),
        Step("example-worker", Standing(FAILED, word="Unhealthy", ended=timezone.now()), by=HOST),
    )
    steps = (
        _opened(),
        Step("Checks", Standing(DONE, "2 of 2 passed", word="Passed"), passed, by=GITHUB),
        Step("Change approval", Standing(DONE, by="casey", word="Approved", ended=since), by=PERSON),
        Step("Merge", Standing(DONE, "Example pull request merged.", word="Done", url=_PULL, ended=since), by=GITHUB),
        Step(
            "Apply",
            Standing(DONE, word="Done", url="/example/runs/2/", ended=since),
            (Step("example-host", Standing(DONE, word="Success", url=_DEPLOYMENTS), by=GITHUB),),
            by=HOST,
        ),
        Step("Health check", Standing(FAILED, word="Unhealthy", ended=timezone.now()), apps, by=HOST),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


def _at_approve(*after: Step, standing: Standing | None = None) -> dict[str, Sequence]:
    """Its checks passed, the person's Approve step standing as ``standing``, and ``after`` it."""

    checks = (_check("validate", DONE, "Passed", "58 s"),)
    steps = (
        _opened(),
        Step("Checks", Standing(DONE, "1 of 1 passed", word="Passed"), checks, by=GITHUB),
        Step("Change approval", standing or Standing(IDLE), by=PERSON),
        *after,
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


def _failed() -> dict[str, Sequence]:
    """Its merge refused by GitHub, said why, the approval the person's again."""

    refused = "GitHub cannot merge it"
    merge = Step("Merge", Standing(FAILED, refused, word="Merge refused", url=_PULL), by=GITHUB)
    return _at_approve(merge, *_waiting(*_LATER))


def _held() -> dict[str, Sequence]:
    """The person's step held, in a few words linked to the page that settles it."""

    return _at_approve(
        *_waiting(*_AFTER, *_LATER), standing=Standing(IDLE, word="Needs a playbook", url="/example/playbooks/")
    )


def _stopped() -> dict[str, Sequence]:
    """The person's step stopped, saying why under it."""

    stopped = Standing(FAILED, "Its branch has a newer commit", word="Stopped")
    return _at_approve(*_waiting(*_AFTER, *_LATER), standing=stopped)


def _retry() -> dict[str, Sequence]:
    """An apply that failed on a machine, the person's to take again, its deployment folded."""

    deployment = Step("example-host", Standing(FAILED, word="Failure", url=_DEPLOYMENTS), by=GITHUB)
    steps = (
        _opened(),
        Step(
            "Checks",
            Standing(DONE, "1 of 1 passed", word="Passed"),
            (_check("validate", DONE, "Passed", "58 s"),),
            by=GITHUB,
        ),
        Step("Change approval", Standing(DONE, word="Approved"), by=PERSON),
        Step("Merge", Standing(DONE, word="Done", url=_PULL), by=GITHUB),
        Step("Apply", Standing(FAILED, word="Failed", url="/example/runs/2/"), (deployment,), by=PERSON),
        *_waiting(_LATER[1]),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


# The held update as its page draws it while the page's head offers its press.
_LISTED = '{% section "Example update" %}{% steps of=sequence listed=True %}{% endsection %}'

STATES = {
    "sequence": Example(_DRAWN, _under_way),
    "sequence-failing": Example(_DRAWN, _failing),
    "sequence-ended": Example(_DRAWN, _ended),
    "sequence-failed": Example(_DRAWN, _failed),
    "sequence-held": Example(_DRAWN, _held),
    "sequence-stopped": Example(_DRAWN, _stopped),
    "sequence-retry": Example(_DRAWN, _retry),
    "sequence-listed": Example(_LISTED, _held),
    "sequence-unoffered": Example(_DRAWN, partial(_at_approve, *_waiting(*_AFTER, *_LATER))),
}
