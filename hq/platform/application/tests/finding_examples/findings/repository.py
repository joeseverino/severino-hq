from dataclasses import replace
from datetime import timedelta
from typing import Any

from hq.domains.projects.models import Project

from .... import deploy_outcomes
from ....decisions import Doing
from ....findings.steps import Do
from ....github_estate_testing import check_runs
from ....github_posture import EXAMPLES as POSTURE
from ....plugin_testing import installed, sibling
from ....tone import Tone
from .. import AT, NOW, Ago, Example, Examples, Raised, Says, ago, stored

KIND = "github.repository"
RUN_KIND = "github.workflow_run"
ALPHA = {
    "connection_ref": "github",
    "repository": "example/alpha",
    "url": "https://github.com/example/alpha",
    "default_branch": "main",
    "head": {"sha": "abc"},
}


def alpha(raises: tuple[Says, ...] = (), runs: tuple[dict, ...] = (), **record) -> Example:
    """example/alpha, as its last read stated it, with ``record`` said of it
    and ``runs`` its workflows' runs."""

    named = {"connection_ref": ALPHA["connection_ref"], "repository": ALPHA["repository"]}
    readings = {KIND: ({**ALPHA, **record},), RUN_KIND: tuple(named | run for run in runs)}
    return Example(readings=readings, raises=raises)


RUN = "https://github.com/example/alpha/actions/runs/9"


def waiting(since: Ago) -> list[dict]:
    return [{"id": 9, "name": "Compose", "environments": ["production"], "created_at": since, "url": RUN}]


def told_since_read(example: Example, *events: tuple[str, str, dict[str, Any]]) -> Example:
    """``example`` with each of ``events``, an event, what it is about and
    what its body says over its fact's example, told of example/alpha since
    its read."""

    def given() -> None:
        from ....inbound_testing import told

        for event, about, says in events:
            told(ALPHA["repository"], event, about, says, at=AT + timedelta(seconds=1))

    return replace(example, given=given)


def approved_since_read() -> Example:
    """A run the read holds waiting, its release queued, whose
    deployment_status event since says its deploy began."""

    standings = deploy_outcomes.standings()
    began = {"environment": "production", **standings[deploy_outcomes.DEPLOYING], "url": RUN, "image": "", "run": ""}
    queued = {
        "environment": "production",
        "sha": "abc",
        **standings[deploy_outcomes.AWAITING],
        "created_at": ago(hours=3),
        "url": RUN,
    }
    return told_since_read(
        alpha(waiting=waiting(ago(hours=3)), deployments=[queued]), ("deployment_status.created", "abc", began)
    )


# A run of CI on main, as its event says it ended, since the read.
TOLD_FAILED = ("workflow_run.completed", "abc", {"id": "9", "status": "completed", "conclusion": "failure", "url": RUN})
SUITE_FAILED = ("check_suite.completed", "abc", {"conclusion": "failure"})


def dependabot(fixed: str | None) -> dict:
    """An open high alert, fixed in ``fixed`` or in nothing released yet."""

    return {
        "number": 8,
        "package": "example-tiff",
        "ecosystem": "pip",
        "manifest_path": "uv.lock",
        "severity": "high",
        "first_patched_version": fixed,
        "url": "https://github.com/example/alpha/security/dependabot/8",
    }


UPGRADE = Do("Upgrade the dependency each Dependabot alert names.", label="Upgrade dependencies")


def alerted(
    presses: tuple[str, ...] = (),
    steps: tuple[Do, ...] = (UPGRADE,),
    line: str = "alpha: 1 serious alert",
    updating: str = "",
    **record,
) -> Example:
    """example/alpha, its workflows read, with one alert a released version
    fixes, and an open update of the package ``updating`` names."""

    said = {"alerts": {"dependabot": {"high": 1}}, "pins": [], "called_workflows": [], **record}
    example = alpha(
        dependabot_alerts=[dependabot("4.7.1")], raises=(Raised(line, presses=presses, steps=steps),), **said
    )
    pull = {"repository": ALPHA["repository"], "number": 9, "branch": f"renovate/{updating}", "title": updating}
    pulls = ({**pull, "connection_ref": ALPHA["connection_ref"]},) if updating else ()
    return replace(example, readings={**example.readings, "github.open_pull_request": pulls})


def projected(example: Example, **fields: Any) -> Example:
    """``example`` with example/alpha a project of HQ's, with ``fields``."""

    def given() -> None:
        Project.objects.create(name="Alpha", slug="alpha", repository_url=ALPHA["url"], **fields)

    return replace(example, given=given)


def admission(days: float) -> list[dict]:
    """example.alpha's admission, lapsing in ``days`` days."""

    return [{"name": "admission-example.alpha", "expires_at": ago(days=-days, hours=-1)}]


def composing(example: Example, *extensions: str) -> Example:
    """``example`` read while only ``extensions`` are composed, each built from example/alpha."""

    built = (sibling(identifier=identifier) for identifier in extensions)
    alphas = tuple((replace(manifest, source_repository=ALPHA["repository"]), made) for manifest, made in built)
    return replace(example, given=lambda: installed(*alphas, alone=True))


def access(**changes) -> dict:
    """The access of the standard's kept repository, with ``changes``."""

    return {**POSTURE.kept["access"], **changes}


# A failing job as the reading says why: a lock that refuses an install, its
# cause above the exit GitHub marks, and a standard library fixed in a later
# release, its report many lines above it.
UNLOCKED = {
    "step": "Install tools",
    "error": "The process '/home/runner/.local/bin/mise' failed with exit code 1",
    "log": [
        "[command]/home/runner/.local/bin/mise install",
        "mise ERROR Failed to install aqua:astral-sh/uv@0.13.10: uv@0.13.10 is not in the lockfile",
        "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information",
    ],
}
VULNERABLE = {
    "step": "Scan",
    "error": "Process completed with exit code 3.",
    "log": [
        "=== Symbol Results ===",
        "Vulnerability #1: GO-2026-6859",
        "    A crafted request can exhaust a server's memory in net/http.",
        "  Standard library",
        "    Found in: net/http@go1.27.3",
        "    Fixed in: net/http@go1.27.4",
        "Your code is affected by 1 vulnerability from the Go standard library.",
    ],
}
# An error the tool marks itself says why on its own.
MARKED = {"step": "Lint", "error": "main.go:3:1: undefined: example", "log": ["golangci-lint run"]}
# A job whose public log only points at its sealed failure logs, which the
# controller opened: what they say is why.
SEALED = {
    "step": "Run the composed suite",
    "error": "The admitted set does not compose. The reason is in this run's sealed failure logs.",
    "log": [],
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
# A job whose step marks only its exit, its log's last lines output before
# the failure, and whose check run's failure annotations say what failed.
ANNOTATED = {
    "step": "Run the composed suite",
    "error": "Process completed with exit code 1.",
    "log": ["Ran 812 tests in 41.2s", "Destroying test database for alias 'default'..."],
    "annotations": [
        {"path": "example/alpha/tests.py", "line": 12, "level": "failure", "message": "FAIL: test_routes\nTraceback"},
        {"path": ".github", "level": "warning", "message": "Node.js 20 actions are deprecated."},
        {"path": ".github", "level": "failure", "message": "composed suite: FAILED"},
        {"path": ".github", "level": "failure", "message": "Process completed with exit code 1."},
    ],
}
# A job GitHub stopped at its time limit: the step it was at, and why as its annotations say.
OVERRAN = {
    "step": "Seed the database",
    "error": "The operation was canceled.",
    "log": ["Seeding"],
    "annotations": [
        {"path": ".github", "level": "failure", "message": "The job has exceeded the maximum execution time of 30m0s"}
    ],
}
# A job whose log says nothing of why it failed.
UNSAID = {"step": "Run tests", "error": "Process completed with exit code 1.", "log": ["Ran 812 tests in 41.2s"]}
# A check no workflow owns, as its output says why: its title and summary.
DENIED = {"error": "1 dependency has a denied license", "log": ["example-lib 1.2.0: GPL-3.0 is denied"]}


def failed(conclusion: str = "failure", **failures: dict) -> dict[str, Any]:
    """The record of a workflow run whose jobs failed as ``failures`` say, and what it came to."""

    jobs = check_runs(**dict.fromkeys(failures, "failure"))
    run = {
        "name": "CI",
        "branch": "main",
        "conclusion": conclusion,
        "url": "https://github.com/example/alpha/actions/runs/1",
        "jobs": jobs,
    }
    return {"check_runs": jobs, "failures": failures, "runs": (run,)}


QUIET = alpha(check_runs=check_runs(test="success"), alerts={"code_scanning": {"low": 2}})
SERIOUS = Tone.SERIOUS
WAITS = "alpha: Deploy to production needs your approval"


def pin(uses: str) -> dict:
    """One ``uses:`` line of its CI."""

    action, _, ref = uses.rpartition("@")
    return {"path": ".github/workflows/ci.yml", "uses": uses, "action": action, "ref": ref, "sha": "a" * 40}


def unpinned(*uses: dict, source: str = "https://github.com/example/host", raises=(), **record) -> Example:
    """example/alpha, or the repository ``record`` names, not requiring pinning, its
    ``uses`` lines read, HQ built from ``source``."""

    held = {"private": True, "access": access(pinning_required=False), "variables": [], "pins": list(uses)}
    return replace(alpha(raises=raises, **held, **record), settings={"SEVERINO_HQ_SOURCE": source})


HOSTS = (
    pin("example/host/.github/workflows/plugin-checks.yml@main"),
    pin("example/host/.github/actions/admit-plugin@main"),
)
UNPINNED = "Unpinned actions can run"

EXAMPLES = (
    Examples(
        "github-waiting",
        # Held for hours, it is serious.
        fires=(
            alpha(waiting=waiting(ago(hours=3)), raises=(Raised(WAITS, severity=SERIOUS),)),
            # A run held for its reviewer is a change to approve, though its approval is GitHub's.
            alpha(waiting=waiting(ago(minutes=5)), raises=(Raised(WAITS, asks=Doing.APPROVE),)),
            # The run deployed to another environment first, which decides nothing of production's.
            alpha(
                waiting=waiting(ago(minutes=5)),
                deployments=[{"environment": "staging", "state": "success", "url": RUN}],
                raises=(WAITS,),
            ),
        ),
        # Approved: the event that says its deploy began clears it before the next read.
        quiet=(QUIET, approved_since_read()),
    ),
    Examples(
        "github-failing",
        fires=(
            alpha(check_runs=check_runs(lint="failure"), raises=("alpha: Failing on main",)),
            # A job of a workflow run says the step it failed at, and why where
            # its log was read.
            alpha(
                check_runs=check_runs(lint="failure", test="failure"),
                failures={"test": {"step": "Run tests"}},
                raises=(
                    Raised("alpha: Failing on main", gist="Failing jobs: lint, test (at Run tests). Cause unknown"),
                ),
            ),
            # A check no workflow owns says why in its own output.
            alpha(
                check_runs=check_runs(license="failure"),
                failures={"license": DENIED},
                raises=(
                    Raised("alpha: Failing on main", gist="Failing job: license. 1 dependency has a denied license"),
                ),
            ),
            alpha(
                **failed(ci=UNLOCKED),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing job: ci (at Install tools). mise ERROR Failed to install"
                        " aqua:astral-sh/uv@0.13.10: uv@0.13.10 is not in the lockfile",
                    ),
                ),
            ),
            # Its check run's failure annotations say why, over the output before the failure;
            # with nothing that says, it says so, and still leads to the run.
            alpha(
                **failed(compose=ANNOTATED),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing job: compose (at Run the composed suite). FAIL: test_routes; composed suite: FAILED",
                        primary=("Open run", "https://github.com/example/alpha/actions/runs/1"),
                    ),
                ),
            ),
            # Its run timed out with it, and is the one to open.
            alpha(
                **failed("timed_out", estate=OVERRAN),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing job: estate (at Seed the database)."
                        " The job has exceeded the maximum execution time of 30m0s",
                        primary=("Open run", "https://github.com/example/alpha/actions/runs/1"),
                    ),
                ),
            ),
            alpha(
                **failed(test=UNSAID),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing job: test (at Run tests). Cause unknown",
                        primary=("Open run", "https://github.com/example/alpha/actions/runs/1"),
                    ),
                ),
            ),
            alpha(
                **failed(build=SEALED),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing job: build (at Run the composed suite)."
                        " ERROR: test_routes (example.alpha.tests.RouteTests)",
                    ),
                ),
            ),
            alpha(
                **failed(scan=VULNERABLE, lint=MARKED),
                raises=(
                    Raised(
                        "alpha: Failing on main",
                        gist="Failing jobs: lint (at Lint), scan (at Scan). lint: main.go:3:1: undefined:"
                        " example. scan: Vulnerability #1: GO-2026-6859",
                        steps=(
                            Do(
                                "Move Go to go1.27.4, the release that fixes GO-2026-6859 in net/http.",
                                value="go1.27.4",
                                label="Upgrade Go",
                            ),
                        ),
                    ),
                ),
            ),
            # A suite of its head told failing since the read fails it at
            # once, and the run told failing leads to itself.
            told_since_read(
                alpha(
                    check_runs=check_runs(test=""),
                    raises=(Raised("alpha: Failing on main", primary=("Open run", RUN)),),
                ),
                SUITE_FAILED,
                TOLD_FAILED,
            ),
        ),
        # A push since the read moved main past the commit read failing, and
        # a suite told failing is of a commit main no longer heads.
        quiet=(
            QUIET,
            told_since_read(alpha(check_runs=check_runs(lint="failure")), ("push", "def", {"ref": "refs/heads/main"})),
            told_since_read(QUIET, ("check_suite.completed", "old", {"conclusion": "failure"})),
            # A run dispatched at main's head may check another commit: the next read says.
            told_since_read(
                QUIET,
                (TOLD_FAILED[0], "abc", {**TOLD_FAILED[2], "event": "workflow_dispatch"}),
                ("workflow_job.completed", "abc", {"name": "report", "conclusion": "failure", "url": f"{RUN}/job/1"}),
            ),
        ),
    ),
    Examples(
        "github-unverified",
        fires=(
            alpha(
                deployments=[
                    {
                        "environment": "production",
                        "url": "u",
                        "state": "failure",
                        "outcome": "refused",
                    }
                ],
                raises=("alpha: Its last deploy refused an unsigned image",),
            ),
        ),
        # A deploy that failed after its signature was verified, or before it was read.
        quiet=(
            QUIET,
            alpha(
                deployments=[{"environment": "production", "url": "u", "state": "error", "outcome": "rollback-failed"}]
            ),
            alpha(
                deployments=[{"environment": "production", "url": "u", "state": "failure", "outcome": "not-deployed"}]
            ),
        ),
    ),
    Examples(
        "github-alerts",
        fires=(
            alpha(
                alerts={"code_scanning": {"critical": 1, "low": 4}},
                raises=(Raised("alpha: 1 serious alert", severity=SERIOUS),),
            ),
            alpha(
                alerts={"leaked_credentials": {"leaked": 1}},
                raises=(Raised("alpha: 1 leaked credential", severity=SERIOUS),),
            ),
            # Beside another kind, each is counted, and each is answered by a step of its own.
            alpha(
                alerts={"leaked_credentials": {"leaked": 1}, "dependabot": {"high": 1}},
                raises=(
                    Raised(
                        "alpha: 2 serious alerts",
                        severity=SERIOUS,
                        evidence=(("Dependabot alerts", "1 high"), ("Leaked credential alerts", "1 leaked")),
                        steps=(
                            UPGRADE,
                            Do("Revoke each leaked credential, then close its alert.", label="Revoke credentials"),
                        ),
                    ),
                ),
            ),
            # An old reading tells what was read then, never what is so now.
            Example(
                readings={KIND: stored({**ALPHA, "alerts": {"dependabot": {"critical": 1}}}, age=ago(days=9).age)},
                raises=(Raised("alpha: 1 serious alert was open", notice="2026-01-06T12:00:00+00:00"),),
            ),
            # One no released version fixes yet stands as a finding, and asks no one to act.
            alpha(
                alerts={"dependabot": {"high": 1}},
                dependabot_alerts=[dependabot(None)],
                raises=("alpha: 1 serious alert",),
            ),
            # One a release fixes is HQ's to update: by its run, or by turning that on where nothing updates it.
            projected(alerted(presses=("project.dependency_updates.run",), steps=()), dependency_updates=True),
            projected(alerted(presses=("project.dependency_updates.set",), steps=())),
            # Beside another kind, whose step stays a person's.
            projected(
                alerted(
                    presses=("project.dependency_updates.run",),
                    steps=(Do("Fix the code each code scanning alert flags.", label="Fix code"),),
                    line="alpha: 2 serious alerts",
                    alerts={"dependabot": {"high": 1}, "code_scanning": {"high": 1}},
                ),
                dependency_updates=True,
            ),
            # Left alone where its own Renovate updates it, or an open update already answers it.
            projected(alerted(called_workflows=["example/.github/.github/workflows/renovate.yml"])),
            projected(alerted(updating="example-tiff"), dependency_updates=True),
        ),
        quiet=(QUIET, alpha(alerts={"leaked_credentials": {"leaked": 0}, "dependabot": {}})),
    ),
    Examples(
        "github-artifact",
        # It leads to the workflow that makes it.
        fires=(
            composing(
                alpha(
                    artifacts=admission(6),
                    raises=(
                        Raised(
                            "alpha: Its admission lapses in 6\xa0days",
                            primary=(
                                "Open workflow",
                                "https://github.com/example/alpha/actions/workflows/admit-plugin.yml",
                            ),
                        ),
                    ),
                ),
                "example.alpha",
            ),
        ),
        # Compose reads no admission of an extension it does not compose, from that repository or another.
        quiet=(
            QUIET,
            composing(alpha(artifacts=admission(2)), "example.beta"),
            composing(alpha(artifacts=admission(2))),
        ),
    ),
    Examples(
        "github-posture",
        # An archived repository is held to nothing.
        fires=(
            Example(
                readings={
                    KIND: tuple(
                        {
                            **ALPHA,
                            "repository": f"example/{name}",
                            "url": f"https://github.com/example/{name}",
                            "private": True,
                            "access": access(vulnerability_alerts=False),
                            "variables": [],
                            "archived": name == "retired",
                        }
                        for name in ("kept", "retired")
                    )
                },
                raises=(Raised("Vulnerability alerts are off", evidence=(("Not met in", "kept"),)),),
            ),
            # HQ's own workflows are followed at main on purpose, and nothing else is: no other
            # action beside them, not the repository HQ is built from, and no host unnamed.
            unpinned(*HOSTS, pin("actions/checkout@v4"), raises=(UNPINNED,)),
            unpinned(*HOSTS, repository="example/host", raises=(UNPINNED,)),
            unpinned(*HOSTS, source="", raises=(UNPINNED,)),
        ),
        quiet=(alpha(private=True, access=access(), variables=[], read_at=NOW), unpinned(*HOSTS)),
    ),
)
