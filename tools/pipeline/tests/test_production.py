"""The release production ran before a release, and what it runs now, from GitHub's deployments."""

import json
from unittest import mock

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

    def changes(self, commit, *, brings=(), removes=(), deployments=DEPLOYMENTS):
        """What deploying ``commit`` says it changes, against the comparisons GitHub answers with."""

        def commit_of(number, subject):
            return {"sha": f"{number:040}", "commit": {"message": subject}}

        def compared(path):
            subjects = brings if path.endswith(commit) else removes
            found = [commit_of(number, subject) for number, subject in enumerate(subjects, 1)]
            base = commit_of(0, "Show <b>each</b> thing @once (#7)")
            return {"base_commit": base, "commits": found, "total_commits": len(found)}

        with mock.patch.object(production, "_gh", side_effect=compared):
            return production.changes(production.timeline(deployments), commit, "https://github.example.com/o/r")

    def test_a_deploy_says_whether_it_brings_puts_back_or_repeats_a_release(self):
        """Its title is anyone's to write and the page is public, so it is shown and never read as Markdown."""

        title = r"[Show \<b\>each\<\/b\> thing \@once \(\#7\)](https://github.example.com/o/r/pull/7)"
        # Resolve has recorded the deploy's own deployment by then.
        asked = [deployment(OLDER, *BEGUN[1:]), *DEPLOYMENTS]
        brings = self.changes(NEWER, brings=["Draw it"])
        back = self.changes(OLDER, removes=["Draw it"], deployments=asked)
        for said, opens, holds in (
            (brings, f"### Deploys {title}", "It also brings:"),
            (back, f"### Puts back {title}", "It takes out of production:"),
            (self.changes(RELEASE), f"### Deploys {title} again", "Production already runs this commit."),
            (self.changes(NEWER, deployments=[]), f"### Deploys {title}", "No release was live before it."),
        ):
            with self.subTest(holds):
                self.assertEqual(said[0], opens)
                self.assertIn(holds, said)


class RehearsedTests(SimpleTestCase):
    """What the page says a rehearsal found, from the lines the host's hq-host prints."""

    def said(self, checks, result="pass", failed=""):
        line = f"Rehearsal: result={result} {checks}" if checks else ""
        return "\n".join(production.rehearsed(line, failed, "https://example.com/guide"))

    def test_a_pass_says_whether_hq_keeps_serving(self):
        for overlap, says in (("yes", "keeps serving"), ("no:data-rewritten", "7 seconds in"), ("unread", "may pause")):
            with self.subTest(overlap):
                self.assertIn(says, self.said(f"migrate=ok,7,overlap={overlap}").partition("<details>")[0])

    def test_a_check_that_failed_is_never_folded_away(self):
        """The host prints the lines with the release before, which may name no failed check, or one unknown here."""

        named = self.said("env=ok later=3-refused", "fail", "Failed: later=3-refused. Nothing live was held.")
        self.assertIn("later: 3 refused", named.partition("<details>")[0])
        self.assertIn("<details open>", self.said("migrate=failed,4", "fail"))
        self.assertIn("Not rehearsed", self.said(""))
