"""The release production ran before a release, and what it runs now, from GitHub's deployments."""

import json

from django.test import SimpleTestCase, tag

from hq.platform.application import release_timeline
from tools.pipeline import production

RELEASE = "e" * 40
BEFORE = "c" * 40
OLDER = "b" * 40
NEWER = "f" * 40


def deployment(sha, *statuses):
    """One node of GraphQL's ``Repository.deployments``, its statuses newest first."""
    return {
        "commitOid": sha,
        "statuses": {"nodes": [{"state": state, "description": description} for state, description in statuses]},
    }


LIVE = ("SUCCESS", "Live: passed its health check, and the host is its release")
BEGUN = (("IN_PROGRESS", "Approved: deploying"), ("QUEUED", "Waiting for approval"))
# Newest first, as the query orders them: the release's own run failed once before it went live.
DEPLOYMENTS = [
    deployment(RELEASE, LIVE, *BEGUN),
    deployment(RELEASE, ("FAILURE", "Not deployed: production still runs the previous image"), *BEGUN),
    # Marked inactive once a newer release went live: it was live, all the same.
    deployment(BEFORE, ("INACTIVE", ""), LIVE, *BEGUN),
    deployment(OLDER, ("INACTIVE", ""), LIVE, *BEGUN),
]


def said(sha, deployments):
    """The release before ``sha``, the one running, and the deploy that left it unknown."""
    line = production.timeline(deployments)
    found = (release_timeline.before(line, sha), release_timeline.running(line), release_timeline.unknown_since(line))
    return tuple(each and each.sha for each in found)


# Read from the outcomes the Deploy workflow writes, deploy/outcomes.json.
@tag("source")
class ReleasesTests(SimpleTestCase):
    def test_a_release_is_compared_with_the_one_live_before_it(self):
        for case, deployments, expected in (
            ("live", DEPLOYMENTS, (BEFORE, RELEASE, None)),
            ("never live", DEPLOYMENTS[1:], (BEFORE, BEFORE, None)),
            ("the first", DEPLOYMENTS[:2], (None, RELEASE, None)),
        ):
            with self.subTest(case):
                self.assertEqual(said(RELEASE, deployments), expected)

    def test_a_deploy_that_left_production_unknown_says_so(self):
        """One that left production unknown (a rollback that failed, a deploy
        interrupted after hq-host began) never reads as what production runs."""

        outcomes = json.loads(production.OUTCOMES.read_text())["outcomes"]
        self.assertEqual(outcomes["rollback-failed"]["production"], "unknown")
        runs = {"release": (NEWER, None), "previous": (RELEASE, None), "unknown": (None, NEWER)}
        for name, outcome in outcomes.items():
            newer = deployment(NEWER, (outcome["state"].upper(), outcome["description"]), *BEGUN)
            with self.subTest(outcome=name):
                self.assertEqual(said(NEWER, [newer, *DEPLOYMENTS]), (RELEASE, *runs[outcome["production"]]))
