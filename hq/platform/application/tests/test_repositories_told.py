"""What GitHub tells of a repository, against the answers kept of the estate."""

from datetime import date, timedelta

from django.test import TestCase, tag

from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.projects import dashboard as projects_dashboard
from hq.platform.application import deploy_outcomes
from hq.platform.application.derivation_testing import frozen, uncached
from hq.platform.application.derivations import counting, forget
from hq.platform.application.inbound_testing import told
from hq.platform.application.projection import projection_scope
from hq.platform.application.security import web_principal
from hq.platform.application.tests.host_only import host_only
from hq.platform.core import seeds
from hq.platform.core.example_estate import rehearsals
from hq.platform.core.example_estate.sweep import amend
from hq.platform.core.example_estate.testing import throwaway_media

from .. import dashboard, domains, release_snapshots, service_list
from ..calendar_sources import deploy_events
from ..findings.derived import estate_findings
from ..findings.repository import FAILING
from ..machines import machine_catalog
from ..problems import _by_subject
from ..topology import relation_graph

HQ, BACKUPS = "example/hq", "example/backups"
RUNS = f"https://github.com/{HQ}/actions/runs"
MAIN, PULL, UPDATE, NEXT, NOBODY = rehearsals.RUNNING.sha, "a" * 40, "b" * 40, "c" * 40, "f" * 40

STARTED = {"status": "in_progress", "conclusion": ""}
FAILED = {"status": "completed", "conclusion": "failure"}
PASSED = {"status": "completed", "conclusion": "success"}
AWAITING = deploy_outcomes.standings()[deploy_outcomes.AWAITING]


def _run(number: str, name: str, now: dict[str, str]) -> dict[str, str]:
    return {"id": number, "name": name, "event": "push", "branch": "main", "url": f"{RUNS}/{number}", **now}


def _job(run: str, name: str, now: dict[str, str]) -> dict[str, str]:
    return {"name": name, "url": f"{RUNS}/{run}/job/{run}1", **now}


def _pull(number: str, branch: str) -> dict[str, str]:
    return {"action": "opened", "number": number, "branch": branch}


# What draws a thing told: nothing kept of the estate, the findings, or the map they are read from too.
NOTHING, FINDINGS, MAP = range(3)
# Each thing GitHub tells in turn: of which repository, its event, what it is
# about and what it says, what draws it, and whether HQ's default branch is
# failing after it.
TOLD = (
    (HQ, "workflow_job.completed", NOBODY, _job("70", "test", FAILED), NOTHING, False),
    (HQ, "pull_request.opened", PULL, _pull("900", "words"), NOTHING, False),
    (HQ, "workflow_job.completed", PULL, _job("71", "test", FAILED), NOTHING, False),
    (HQ, "workflow_run.in_progress", MAIN, _run("77", "Lint", STARTED), NOTHING, False),
    (HQ, "workflow_run.completed", MAIN, _run("77", "Lint", FAILED), FINDINGS, True),
    # Failing as before, by another run its link leads to.
    (HQ, "workflow_run.completed", MAIN, _run("78", "Lint", FAILED), FINDINGS, True),
    (HQ, "workflow_job.completed", MAIN, _job("78", "words", FAILED), FINDINGS, True),
    (HQ, "workflow_job.completed", MAIN, _job("78", "words", PASSED), FINDINGS, True),
    (HQ, "workflow_run.completed", MAIN, _run("78", "Lint", PASSED), FINDINGS, False),
    (HQ, "check_suite.completed", MAIN, {**FAILED, "name": "Example", "app": "example"}, FINDINGS, True),
    (HQ, "push", PULL, {"ref": "refs/heads/words"}, FINDINGS, True),
    (HQ, "push", NEXT, {"ref": "refs/heads/main"}, MAP, False),
    (HQ, "deployment_status.created", NEXT, {**AWAITING, "environment": "production", "url": f"{RUNS}/88"}, MAP, False),
    # The run that waits on a reviewer, named, and then the one production's release came from.
    (HQ, "workflow_run.in_progress", NEXT, _run("88", "Deploy", STARTED), FINDINGS, False),
    (HQ, "workflow_run.in_progress", MAIN, _run("4090", "Release", STARTED), FINDINGS, False),
    (HQ, "pull_request.opened", UPDATE, _pull("901", "renovate/web"), MAP, False),
    (HQ, "workflow_job.completed", UPDATE, _job("72", "test", FAILED), MAP, False),
    # A repository its own Renovate updates is offered no run of HQ's for its alerts.
    (BACKUPS, "workflow_run.in_progress", MAIN, _run("9", "Renovate", STARTED), FINDINGS, False),
)
ALERTS = {
    "alerts": {"dependabot": {"high": 1}},
    "dependabot_alerts": [{"number": 8, "package": "example-tiff", "severity": "high", "first_patched_version": "2.0"}],
}


@tag("walk")
class ToldRepositoryTests(TestCase):
    """What an event tells moves the estate's answers where one draws it, and nothing where none does."""

    def _read(self, owner) -> dict[str, object]:
        # What pages are drawn from, and so each answer beneath it. In one scope, as a page
        # reads them, so what several are made from is derived once.
        reader = web_principal(owner)
        with projection_scope():
            return {
                "infrastructure.findings": estate_findings(principal=reader),
                "infrastructure.relations": relation_graph(principal=reader),
                "infrastructure.machines": machine_catalog(),
                "infrastructure.listed_services": service_list._listed(),
                "notifications.by_subject": _by_subject(),
                "notifications.readable": dashboard.readable_notifications(reader),
                "dashboard.sections": domains.domain_dashboard_sections(reader),
                "dashboard.highlights": dashboard.dashboard_highlights(reader),
                "dashboard.snapshot": dashboard._operating_snapshot(reader),
                "dashboard.projects": projects_dashboard._active(),
                "releases.readings": release_snapshots.charted(),
                "calendar.deploys": deploy_events(date(2026, 1, 1), date(2027, 12, 31)),
            }

    def test_each_answer_says_what_github_told_and_what_nothing_draws_derives_none_again(self):
        forget()
        with throwaway_media(), seeds.built("standard") as owner, host_only(), frozen() as clock:
            amend(REPOSITORY_KIND, change=ALERTS, repository=BACKUPS)
            self._read(owner)
            for step, (repository, event, about, says, draws, failing) in enumerate(TOLD):
                clock.shift(timedelta(seconds=1))
                # A push alone says when the repository was last pushed to.
                pushed = {"pushed_at": clock.at.isoformat()} if event == "push" else {}
                told(repository, event, about, says | pushed)
                with counting() as (ran, _served):
                    served = self._read(owner)
                with uncached():
                    anew = self._read(owner)
                fails = [each for each in served["infrastructure.findings"] if (each.rule, each.part) == (FAILING, HQ)]
                with self.subTest(step=step, event=event):
                    self.assertEqual([name for name in anew if served[name] != anew[name]], [])
                    self.assertEqual((ran["infrastructure.findings"] > 0) + (ran["infrastructure.topology"] > 0), draws)
                    self.assertEqual(bool(fails), failing)
