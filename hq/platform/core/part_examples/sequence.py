"""A declared workflow's steps as ``{% steps of=... %}`` draws them: under way
with its checks folded, a check failing that opens its fold and names it, one that ran to
its end with a part that failed, one whose merge GitHub refused, one whose
person's step is held by a run in its way, its press in that step's line, one whose
person's step stopped, saying why beside its press, and one whose person's step folds its
parts, its press under the fold."""

from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from hq.platform.core.template_parts import Example
lazy from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
lazy from hq.domains.control_plane.observations.host import PROVIDER as HOST
lazy from hq.platform.application.asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
lazy from hq.platform.application.pages import PageAction
lazy from hq.platform.application.sequences import PERSON, Sequence, Step

_PULL = "https://github.com/example/apps/pull/58"
_DEPLOYMENTS = "https://github.com/example/apps/deployments/example-host"
_KEY = "app_update:example/apps#58"
_DRAWN = '{% section "Example update" %}{% steps of=sequence %}{% endsection %}'


def _waiting(*titles: str) -> tuple[Step, ...]:
    return tuple(Step(title, Standing(IDLE), by=HOST) for title in titles)


_AFTER = ("Merge",)
_LATER = ("Apply", "Health check")


def _check(name: str, state: str, word: str, note: str, *, told: bool = False) -> Step:
    url = f"https://github.com/example/apps/actions/runs/{len(name)}"
    return Step(name, Standing(state, note, word=word, url=url), by=GITHUB, told=told)


def _opened() -> Step:
    return Step("Pull request", Standing(DONE, "#58", word="Opened", url=_PULL), by=GITHUB)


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
        Step("Approve", Standing(IDLE), by=PERSON),
        *_waiting(*_AFTER, *_LATER),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


def _under_way() -> dict[str, Sequence]:
    """Its checks running, folded, one told by GitHub since the read, drawn
    again alone as the estate's records commit."""

    drawn = _checking(
        _check("validate", DONE, "Passed", "58 s"),
        _check("scan", RUNNING, "Running", "since 1 minute ago", told=True),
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
        Step("example-app", Standing(DONE, "just now", word="Healthy"), by=HOST),
        Step("example-worker", Standing(FAILED, "just now", word="Unhealthy"), by=HOST),
    )
    steps = (
        _opened(),
        Step("Checks", Standing(DONE, "2 of 2 passed", word="Passed"), passed, by=GITHUB),
        Step("Approve", Standing(DONE, word="Approved"), by=PERSON),
        Step("Merge", Standing(DONE, word="Done", url=_PULL), by=GITHUB),
        Step(
            "Apply",
            Standing(DONE, since=since, word="Done", url="/example/runs/2/"),
            (Step("example-host", Standing(DONE, word="Success", url=_DEPLOYMENTS), by=GITHUB),),
            by=HOST,
        ),
        Step("Health check", Standing(FAILED, word="Unhealthy"), apps, by=HOST),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


def _failed() -> dict[str, Sequence]:
    """Its merge refused by GitHub, said why, the approval the person's again."""

    refused = "GitHub says it cannot merge it as it stands"
    checks = (_check("validate", DONE, "Passed", "58 s"),)
    steps = (
        _opened(),
        Step("Checks", Standing(DONE, "1 of 1 passed", word="Passed"), checks, by=GITHUB),
        Step("Approve", Standing(IDLE), by=PERSON),
        Step("Merge", Standing(FAILED, refused, word="Merge refused", url=_PULL), by=GITHUB),
        *_waiting(*_LATER),
    )
    return {"sequence": Sequence(_KEY, "example/apps#58", steps)}


_REASON = "example-host is busy with a run of “Empty a cache”. Ask again once that run ends."


def _approve(standing: Standing, reason: str) -> dict[str, object]:
    """The person's Approve step standing as ``standing``, its press refused for ``reason``."""

    checks = (_check("validate", DONE, "Passed", "58 s"),)
    steps = (
        _opened(),
        Step("Checks", Standing(DONE, "1 of 1 passed", word="Passed"), checks, by=GITHUB),
        Step("Approve", standing, by=PERSON),
        *_waiting(*_AFTER, *_LATER),
    )
    press = PageAction("Approve example", "/example/approve/", refusal=reason)
    return {"sequence": Sequence(_KEY, "example/apps#58", steps), "press": press}


def _held() -> dict[str, object]:
    """The person's step held by another run on its machine: the run named in
    short and linked beside its disabled press, whose reason is its
    description, never a line of the page."""

    return _approve(Standing(IDLE, word="Waiting on 0a1b2c3d", url="/example/runs/3/"), _REASON)


def _refused() -> dict[str, object]:
    """The person's step whose press its command refuses with nothing named
    to clear it: the reason itself drawn beside the disabled press, so a
    refused press never stands alone."""

    return _approve(Standing(IDLE), "Its pull request conflicts with its base branch.")


def _stopped() -> dict[str, object]:
    """The person's step stopped, its press refused for another reason: the
    step says why it stopped once, under it, beside the disabled press."""

    return _approve(
        Standing(FAILED, "Its branch has a commit HQ did not make", word="Stopped"),
        "Its checks are running. Approve it once they pass.",
    )


def _retry() -> dict[str, object]:
    """An apply that failed on a machine, the person's to take again: the
    step folds its deployment, and its press stands under the fold."""

    deployment = Step("example-host", Standing(FAILED, word="Failure", url=_DEPLOYMENTS), by=GITHUB)
    steps = (
        _opened(),
        Step(
            "Checks",
            Standing(DONE, "1 of 1 passed", word="Passed"),
            (_check("validate", DONE, "Passed", "58 s"),),
            by=GITHUB,
        ),
        Step("Approve", Standing(DONE, word="Approved"), by=PERSON),
        Step("Merge", Standing(DONE, word="Done", url=_PULL), by=GITHUB),
        Step("Apply", Standing(FAILED, word="Failed", url="/example/runs/2/"), (deployment,), by=PERSON),
        *_waiting(_LATER[1]),
    )
    press = PageAction("Apply example", "/example/apply/")
    return {"sequence": Sequence(_KEY, "example/apps#58", steps), "press": press}


_PRESSED = '{% section "Example update" %}{% steps of=sequence press=press %}{% endsection %}'
# The held update as a record's page draws it while its card lists the
# update's row, which carries the press: the person's step its mark and title.
_LISTED = '{% section "Example update" %}{% steps of=sequence press=press listed=True %}{% endsection %}'

STATES = {
    "sequence": Example(_DRAWN, _under_way),
    "sequence-failing": Example(_DRAWN, _failing),
    "sequence-ended": Example(_DRAWN, _ended),
    "sequence-failed": Example(_DRAWN, _failed),
    "sequence-held": Example(_PRESSED, _held),
    "sequence-refused": Example(_PRESSED, _refused),
    "sequence-stopped": Example(_PRESSED, _stopped),
    "sequence-retry": Example(_PRESSED, _retry),
    "sequence-listed": Example(_LISTED, _held),
}
