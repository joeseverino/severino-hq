from django.test import SimpleTestCase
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

from ..github_estate import Repository, workflow_run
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
    "checks": {"state": "failure", "total": 2, "failing": ["test"], "running": 0, "names": ["build", "test"]},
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
    "checks": None,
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


def repository(**record) -> Repository:
    """example/alpha as its record is stored."""

    held = {"connection_ref": "github-app", "repository": "example/alpha"}
    return Repository("example/alpha", RepositoryRecord.model_validate({**held, **record}), None)


class ToneTests(SimpleTestCase):
    def test_a_finished_run_with_no_verdict_is_neutral(self):
        skipped = {"repository": "example/alpha", "status": "completed", "conclusion": "skipped"}

        named, _when = workflow_run(WorkflowRunRecord.model_validate({"connection_ref": "github", **skipped}))
        (state,) = named.parts

        self.assertEqual(state.tone, "neutral")

    def test_alerts_are_serious_by_a_serious_one_attention_by_any_good_when_clear_and_toneless_unoffered(self):
        def tone(**counts):
            return repository(alerts={"dependabot": counts}).alerts_said.tone

        self.assertEqual((tone(high=1, low=2), tone(low=1), tone(low=0)), ("serious", "attention", "good"))
        self.assertEqual(repository().alerts_said.tone, "")
