"""The release production ran before a release, and what it runs now, from GitHub's deployments."""

import json

from django.test import SimpleTestCase, tag

from tools.pipeline import production

RELEASE = "e" * 40
BEFORE = "c" * 40
OLDER = "b" * 40
NEWER = "f" * 40


def deployment(ident, sha, created_at):
    """One entry of `GET /repos/{owner}/{repo}/deployments`, as the REST API returns it."""
    return {
        "id": ident,
        "sha": sha,
        "ref": sha,
        "task": "deploy",
        "environment": "production",
        "production_environment": True,
        "created_at": created_at,
        "payload": {"image": "ghcr.example.com/hq@sha256:" + "0" * 64},
    }


def status(state, description="Live: passed its health check"):
    """One entry of `GET .../deployments/{id}/statuses`."""
    return {
        "state": state,
        "description": description,
        "environment": "production",
        "created_at": "2026-10-25T00:40:17Z",
    }


# Newest first, as the API lists them: the release's own run failed once before it went live.
DEPLOYMENTS = [
    deployment(5, RELEASE, "2026-10-31T05:00:00Z"),
    deployment(4, RELEASE, "2026-10-31T02:19:12Z"),
    deployment(3, BEFORE, "2026-10-25T00:36:00Z"),
    deployment(2, OLDER, "2026-10-22T17:16:35Z"),
]
STATUSES = {
    5: [status("success"), status("in_progress"), status("queued")],
    4: [status("failure", "Not deployed"), status("in_progress"), status("queued")],
    # Marked inactive once a newer release went live: it was live, all the same.
    3: [status("inactive"), status("success"), status("queued")],
    2: [status("inactive"), status("success"), status("queued")],
}


# Read from the outcomes the Deploy workflow writes, deploy/outcomes.json.
@tag("source")
class ReleasesTests(SimpleTestCase):
    def test_a_release_is_compared_with_the_one_live_before_it(self):
        for case, deployments, expected in (
            ("live", DEPLOYMENTS, (BEFORE, True, RELEASE)),
            ("never live", DEPLOYMENTS[1:], (BEFORE, False, BEFORE)),
            ("the first", DEPLOYMENTS[:2], (None, True, RELEASE)),
        ):
            with self.subTest(case):
                found = production.releases(RELEASE, deployments, STATUSES.__getitem__)
                self.assertEqual((found.previous, found.deployed, found.running), expected)

    def test_a_deploy_that_ended_neither_live_nor_not_says_which(self):
        """A release live with a check failed never reads as one that passed,
        nor one that left production unknown (a rollback that failed, a deploy
        interrupted after hq-host began) as what production runs."""

        outcomes = json.loads(production.OUTCOMES.read_text())["outcomes"]
        self.assertEqual(outcomes["rollback-failed"]["production"], "unknown")
        newer = [deployment(6, NEWER, "2026-10-31T09:00:00Z"), *DEPLOYMENTS]
        for name, outcome in outcomes.items():
            reported = [status(outcome["state"], outcome["description"]), status("in_progress")]
            found = production.releases(NEWER, newer, {**STATUSES, 6: reported}.__getitem__)
            unknown = outcome["production"] == "unknown"
            with self.subTest(outcome=name):
                self.assertEqual(found.check_failed, name == "live-check-failed")
                self.assertEqual(found.unknown_since, NEWER if unknown else None)
                self.assertEqual(found.running is None, unknown)
                self.assertEqual(found.previous, RELEASE)
