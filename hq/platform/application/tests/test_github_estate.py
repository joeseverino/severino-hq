"""One repository's reading as HQ holds it, what HQ says of it, and the
commands it writes out to meet a repository's checks."""

import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.observations.github import (
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
    RepositoryRecord,
    WorkflowRunRecord,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts
from hq.domains.projects.models import Project
from hq.platform.application.markup_testing import hrefs, select
from hq.platform.core.testing import SignedInTestCase

from ..absence import NotRead
from ..findings.derived import finding_key
from ..findings.steps import ByHand
from ..github_estate import Repository, repositories, workflow_run
from ..github_estate_testing import check_runs
from ..inbound_testing import told
from ..notification_sources import INFRASTRUCTURE, raised
from ..repo_rules import EXAMPLES, STANDARD
from ..report_testing import refused_part


def store(pull_requests=(), runs=(), **record):
    """One repository's reading, ``example/alpha`` unless ``record`` names
    another, with ``pull_requests`` and ``runs`` the readings of its pass."""

    named = {"connection_ref": "github", "repository": record.get("repository", "example/alpha")}
    held = {
        REPOSITORY_KIND: [
            {
                **named,
                "url": "https://github.com/example/alpha",
                "default_branch": "main",
                "head": {"sha": "abc"},
                **record,
            }
        ],
        PULL_REQUEST_KIND: [named | pull for pull in pull_requests],
        WORKFLOW_RUN_KIND: [named | run for run in runs],
    }
    for kind, records in held.items():
        ProviderInventory.objects.update_or_create(
            kind=kind,
            defaults={
                "records": records,
                "reachable": True,
                "connected": True,
                "observed_at": timezone.now(),
                "refused_parts": clean_refused_parts(kind, [refused_part("dependabot", scope=named["repository"])])
                if kind == REPOSITORY_KIND
                else [],
            },
        )


class RunnerTests(TestCase):
    def test_a_runner_read_busy_is_idle_once_the_job_it_ran_is_told_ended(self):
        """A run that passed on the default branch asks no read, so only its job's own event can say so."""

        store(runners=[{"name": "example-runner", "status": "online", "busy": True}])
        self.assertTrue(repositories()["example/alpha"].runners[0]["busy"])

        told("example/alpha", "workflow_job.completed", "abc", {"runner": "example-runner", "conclusion": "success"})

        self.assertFalse(repositories()["example/alpha"].runners[0]["busy"])


class DispatchedRunTests(TestCase):
    def test_a_run_started_on_a_branch_at_the_head_says_nothing_of_the_default_branch(self):
        """The branch starts at the default branch's head, so both hold the commit the run's job names."""

        ran = {"event": "workflow_dispatch", "sha": "abc", "status": "completed", "conclusion": "failure"}
        jobs = {"build": (7, "main"), "write": (8, "hq/apps/new-app-1")}
        store(runs=[{**ran, "id": run, "name": job, "branch": branch} for job, (run, branch) in jobs.items()])
        for job, (run, _) in jobs.items():
            url = f"https://github.com/example/alpha/actions/runs/{run}/job/{run}1"
            said = {"name": job, "url": url, "conclusion": "failure"}
            told("example/alpha", "workflow_job.completed", "abc", said)

        self.assertEqual([each.name for each in repositories()["example/alpha"].checks.runs], ["build"])


# A record as the controller writes it: one update, one pull request a person
# opened, and Dependabot alerts, one of which the update answers.
UPDATE = {
    "number": 6,
    "title": "Update example-lib to v2",
    "url": "https://github.com/example/alpha/pull/6",
    "author": "renovate[bot]",
    "draft": False,
    "created_at": "2030-01-03T00:00:00Z",
    "updated_at": "2030-01-04T00:00:00Z",
    "head": "eeee",
    "branch": "renovate/example-lib-2.x",
    "labels": ["dependencies", "security"],
    "check_runs": check_runs(build="success", test="failure"),
    # A tool's own words, an image's digest in them, which no line of HQ's may say.
    "failures": {
        "test": {"annotations": [{"level": "failure", "message": f"example/app:2@sha256:{'0' * 64} was refused"}]}
    },
}
BUMP = {
    "number": 5,
    "title": "Bump",
    "url": "https://github.com/example/alpha/pull/5",
    "author": "octo",
    "draft": True,
    "created_at": "2030-01-01T00:00:00Z",
    "updated_at": "2030-01-02T00:00:00Z",
    "head": "bbbb",
    "branch": "bump",
    "labels": [],
}
ANSWERED = {
    "number": 3,
    "package": "Example-Lib",
    "ecosystem": "npm",
    "manifest_path": "web/package.json",
    "severity": "critical",
    "first_patched_version": "2.0.1",
    "url": "https://github.com/example/alpha/security/dependabot/3",
}
UNANSWERED = {
    "number": 2,
    "package": "example.com/unfixed",
    "ecosystem": "go",
    "manifest_path": "go.mod",
    "severity": "high",
    "first_patched_version": None,
    "url": "https://github.com/example/alpha/security/dependabot/2",
}


class ToneTests(SimpleTestCase):
    def test_a_run_with_no_verdict_is_neutral_and_alerts_are_as_serious_as_their_worst(self):
        skipped = {"repository": "example/alpha", "status": "completed", "conclusion": "skipped"}
        named, _when = workflow_run(WorkflowRunRecord.model_validate({"connection_ref": "github", **skipped}))
        self.assertEqual([state.tone for state in named.parts], ["neutral"])

        def tone(**record):
            held = {"connection_ref": "github-app", "repository": "example/alpha"}
            return Repository(
                "example/alpha", RepositoryRecord.model_validate({**held, **record}), None
            ).alerts_said.tone

        for counts, said in (({"high": 1, "low": 2}, "serious"), ({"low": 1}, "attention"), ({"low": 0}, "")):
            self.assertEqual(tone(alerts={"dependabot": counts}), said)
        # Only alerts of every kind read, and none open, are all right.
        self.assertEqual(tone(alerts={"code_scanning": {}, "dependabot": {}, "leaked_credentials": {}}), "good")
        self.assertEqual(tone(), "")


def kept(**changes):
    """The access of the standard's kept repository, with ``changes``."""

    return {**EXAMPLES.kept["access"], **changes}


class RepoRulesViewTests(SignedInTestCase):
    def test_the_page_joins_each_repository_to_its_project_and_leads_with_what_is_not_met(self):
        unread = self.client.get(reverse("repo-rules"))
        self.assertContains(unread, NotRead.HEAD)
        self.assertContains(unread, "Connect GitHub App")

        project = Project.objects.create(name="Alpha", slug="alpha", repository_url="https://github.com/example/alpha")
        store(private=True, access=kept(), variables=[])
        met = self.client.get(reverse("repo-rules"))
        self.assertIn(project.get_absolute_url(), hrefs(met))
        self.assertFalse(select(met, "data-notification-title"))

        store(private=True, access=kept(token="write"), variables=["DEPLOY_TOKEN"])
        response = self.client.get(reverse("repo-rules"))
        checks = {check.id: check for check in STANDARD}
        self.assertContains(response, "6 of 8")
        self.assertContains(response, "DEPLOY_TOKEN")
        # A failing check is titled by what is wrong, never by what passing is.
        gaps = [checks["token-read-only"].unmet, checks["no-secret-variables"].unmet]
        self.assertEqual([element.words for element in select(response, "data-notification-title")], gaps)


def pin(uses: str, sha: str = "a" * 40) -> dict[str, str]:
    action, _, ref = uses.rpartition("@")
    return {"path": ".github/workflows/ci.yml", "uses": uses, "action": action, "ref": ref, "sha": sha}


class RepoRulesHelpTests(TestCase):
    def runs(self, key: str, **record) -> list[str]:
        """Each command offered to meet a check example/alpha, read as ``record``, does not."""

        store(private=True, **{"access": kept(), "variables": [], **record})
        item = {finding_key(item): item for item in raised(INFRASTRUCTURE)}[f"finding:repo-rules::{key}"]
        return [step.command for step in item.steps if isinstance(step, ByHand)]

    def test_requiring_pinning_is_offered_last_and_only_where_no_run_it_would_stop_is_left(self):
        def pinning(**record):
            return self.runs("actions-pinned", access=kept(pinning_required=False), **record)

        checkout = pin("actions/checkout@v4")
        # The same line is edited once.
        (edit, setting) = pinning(pins=[checkout, checkout])
        self.assertEqual(edit.count("s/^"), 1)
        self.assertEqual(
            setting,
            "gh api -X PUT repos/example/alpha/actions/permissions -F enabled=true -F sha_pinning_required=true",
        )
        for left, record in {
            "workflows not read": {},
            "a tag that names no commit": {"pins": [pin("example/gone@v1", "")]},
            "another repository's workflow": {
                "pins": [checkout],
                "called_workflows": ["example/shared/.github/workflows/build.yml@" + "c" * 40],
            },
        }.items():
            with self.subTest(left):
                self.assertNotIn("sha_pinning_required", " ".join(pinning(**record)))

    @skipUnless(shutil.which("perl"), "the pasted edit runs perl")
    def test_the_pasted_edit_pins_only_uses_lines_and_keeps_line_endings(self):
        sha = "a" * 40
        before = (
            "jobs:\r\n"
            "  build:\r\n"
            "    steps:\r\n"
            "      - uses: actions/checkout@v4   \r\n"
            "      # - uses: actions/checkout@v4\r\n"
            "      - name: setup\r\n"
            '        uses: "example/setup@v2" # the old tag\r\n'
            "      - uses: actions/checkout@v4.1\r\n"
            "      - run: echo uses: actions/checkout@v4\r\n"
        )
        after = (
            "jobs:\r\n"
            "  build:\r\n"
            "    steps:\r\n"
            f"      - uses: actions/checkout@{sha} # v4\r\n"
            "      # - uses: actions/checkout@v4\r\n"
            "      - name: setup\r\n"
            f"        uses: example/setup@{sha} # v2\r\n"
            "      - uses: actions/checkout@v4.1\r\n"
            "      - run: echo uses: actions/checkout@v4\r\n"
        )
        pins = [pin("actions/checkout@v4"), pin("example/setup@v2")]
        (command, _setting) = self.runs("actions-pinned", access=kept(pinning_required=False), pins=pins)

        with tempfile.TemporaryDirectory() as checkout:
            workflow = Path(checkout, ".github", "workflows", "ci.yml")
            workflow.parent.mkdir(parents=True)
            workflow.write_bytes(before.encode())
            subprocess.run(["/bin/sh", "-c", command], cwd=checkout, check=True)

            self.assertEqual(workflow.read_bytes().decode(), after)
            self.assertEqual(sorted(path.name for path in workflow.parent.iterdir()), ["ci.yml"])

    def test_a_secret_kept_as_a_variable_moves_before_it_is_deleted_and_a_public_one_stays(self):
        variables = ["HQ_APP_CLIENT_ID", "PUBLIC_TURNSTILE_SITE_KEY", "DEPLOY_TARGET"]

        self.assertEqual(
            self.runs("no-secret-variables", variables=variables),
            [
                'gh secret set HQ_APP_CLIENT_ID -R example/alpha --body "$(gh variable get HQ_APP_CLIENT_ID -R example/alpha)"',
                "gh variable delete HQ_APP_CLIENT_ID -R example/alpha",
            ],
        )

    def test_a_collaborator_and_a_writable_key_are_removed_by_name(self):
        guests = [{"login": "example", "role": "admin"}, {"login": "guest", "role": "write"}]
        key = {"title": "deploy", "read_only": False, "last_used": timezone.now().isoformat()}

        self.assertEqual(
            self.runs("only-you", access=kept(collaborators=guests)),
            ["gh api -X DELETE repos/example/alpha/collaborators/guest"],
        )
        self.assertEqual(
            self.runs("keys-read-only", access=kept(deploy_keys=[key]))[0],
            "gh api -X DELETE repos/example/alpha/keys/"
            "$(gh api repos/example/alpha/keys --jq '.[] | select(.title == \"deploy\") | .id')",
        )
