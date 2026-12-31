"""GitHub delivery as HQ declares it, and the workflows it follows.

The controller (controller/providers/github_delivery.go) reads and reports
delivery; its tests hold the check name, the comment marker and the app's
registered permissions.
"""

from django.test import SimpleTestCase, tag


@tag("source")
class PipelineReportTests(SimpleTestCase):
    """The workflows say what HQ's code says, and keep what they must apart."""

    def read(self, *parts):
        from pathlib import Path

        return Path(__file__).resolve().parents[5].joinpath(*parts).read_text()

    def test_hqs_key_never_reaches_the_homelab_runner(self):
        import re

        deploy = self.read(".github", "workflows", "deploy.yml")
        job = re.search(r"\n  deploy:\n(.*?)(?=\n  [a-z]+:\n|\Z)", deploy, re.DOTALL).group(1)

        self.assertIn("self-hosted", job)
        self.assertNotIn("HQ_APP_KEY", job)

    def test_only_deploy_runs_on_the_homelab_and_no_pull_request_starts_it(self):
        import re
        from pathlib import Path

        workflows = Path(__file__).resolve().parents[5] / ".github" / "workflows"
        hosting = sorted(
            path.name
            for path in workflows.glob("*.yml")
            if re.search(r"^\s*runs-on:.*self-hosted", path.read_text(), re.MULTILINE)
        )
        deploy = self.read(".github", "workflows", "deploy.yml")
        triggers = deploy.split("\non:\n", 1)[1].split("\n\n", 1)[0]

        self.assertEqual(hosting, ["deploy.yml"])
        self.assertNotIn("pull_request", triggers)
