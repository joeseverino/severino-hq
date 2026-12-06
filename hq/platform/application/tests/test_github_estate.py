from datetime import timedelta

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.domains.control_plane.observations.github import (
    PULL_REQUEST_KIND,
    REPOSITORY_KIND,
    WORKFLOW_RUN_KIND,
    PullRequestRecord,
    RepositoryRecord,
    WorkflowRunRecord,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts

from ..attention import raised
from ..dashboard import work_queue
from ..findings.derived import finding_key
from ..findings.repository import PROJECTS
from ..freshness import stale_after
from ..github_estate import Repository, workflow_run
from ..report_testing import refused_part


def raised_items():
    """What Projects raises on the queue: its repository rules' findings."""

    return tuple(raised(PROJECTS))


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


def read(ago: timedelta) -> None:
    ProviderInventory.objects.filter(kind=REPOSITORY_KIND).update(observed_at=timezone.now() - ago)


class ReadingAgeTests(TestCase):
    """An item says how old the reading behind it is, and an old reading
    never stands in the queue as something happening now."""

    def test_an_item_from_an_out_of_date_reading_is_a_notice_of_what_was_read(self):
        # A critical alert, serious while the reading is current.
        store(alerts={"dependabot": {"critical": 1}})
        read(stale_after(REPOSITORY_KIND) + timedelta(hours=1))

        (item,) = raised_items()
        queued = [entry for entry in work_queue() if entry["key"].endswith(finding_key(item))]

        self.assertTrue(item.notice)
        self.assertNotEqual(item.severity, "serious")
        self.assertIsNotNone(item.observed_at)
        # Still in the queue, as a notice: an old reading does not vanish.
        self.assertEqual([(entry["notice"], bool(entry["observed_at"])) for entry in queued], [(True, True)])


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


def repository(pull_requests=(), **record) -> Repository:
    """example/alpha as its records are stored, each pull request's given fields its own."""

    held = {"connection_ref": "github-app", "repository": "example/alpha"}
    return Repository(
        "example/alpha",
        RepositoryRecord.model_validate({**held, **record}),
        None,
        pull_requests=tuple(PullRequestRecord.model_validate({**held, **pull}) for pull in pull_requests),
    )


class LeakedCredentialItemTests(TestCase):
    def test_a_leaked_credential_beside_a_high_alert_is_one_item_linking_each_kind(self):
        store(alerts={"leaked_credentials": {"leaked": 1}, "dependabot": {"high": 1}})

        (item,) = raised_items()

        self.assertEqual(item.evidence, (("Dependabot alerts", "1 high"), ("Leaked credential alerts", "1 leaked")))
        self.assertEqual(
            {link.url for link in item.pages}, {f"{ALPHA}/security/dependabot", f"{ALPHA}/security/secret-scanning"}
        )

    def test_each_part_with_alerts_is_answered_by_its_own_step(self):
        store(alerts={"dependabot": {"high": 1}})
        (alone,) = raised_items()
        store(alerts={"leaked_credentials": {"leaked": 1}, "dependabot": {"high": 1}})
        (both,) = raised_items()

        def says(item):
            return " ".join(step.text for step in item.steps).lower()

        self.assertNotIn("revoke", says(alone))
        self.assertIn("revoke", says(both))
        self.assertIn("upgrade", says(both))


ALPHA = "https://github.com/example/alpha"


class WorkflowRunTests(SimpleTestCase):
    def test_a_finished_run_with_no_verdict_is_neutral(self):
        self.assertEqual(
            workflow_run(
                WorkflowRunRecord(
                    connection_ref="github-app", repository="example/alpha", status="completed", conclusion="skipped"
                )
            ).status,
            "neutral",
        )


class ToneTests(SimpleTestCase):
    def test_alerts_are_serious_by_a_serious_one_attention_by_any_good_when_clear_and_toneless_unoffered(self):
        def tone(**counts):
            return repository(alerts={"dependabot": counts}).alerts_said.tone

        self.assertEqual((tone(high=1, low=2), tone(low=1), tone(low=0)), ("serious", "attention", "good"))
        self.assertEqual(repository().alerts_said.tone, "")
