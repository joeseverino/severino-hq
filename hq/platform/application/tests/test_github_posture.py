"""The posture page, and the commands HQ writes out to meet a repository's checks."""

import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest import skipUnless

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.projects.models import Project
from hq.platform.application.markup_testing import hrefs, select
from hq.platform.core.testing import SignedInTestCase

from ..absence import NotRead
from ..attention import raised
from ..findings.derived import finding_key
from ..findings.repository import PROJECTS
from ..findings.steps import ByHand
from ..github_posture import EXAMPLES, STANDARD
from .test_github_estate import store


def kept(**changes):
    """The access of the standard's kept repository, with ``changes``."""

    return {**EXAMPLES.kept["access"], **changes}


class PostureViewTests(SignedInTestCase):
    def test_the_page_leads_with_what_is_not_met(self):
        store(private=True, access=kept(token="write"), variables=["DEPLOY_TOKEN"])

        response = self.client.get(reverse("posture"))

        checks = {check.id: check for check in STANDARD}
        gaps = [checks["token-read-only"].unmet, checks["no-secret-variables"].unmet]
        self.assertContains(response, checks["only-you"].label)
        self.assertContains(response, "6 of 8")
        self.assertContains(response, "DEPLOY_TOKEN")
        # A failing check is titled by what is wrong, never by what passing is.
        self.assertEqual([element.words for element in select(response, "data-attention-title")], gaps)

    def test_a_repository_joins_its_project_and_nothing_read_says_so(self):
        unread = self.client.get(reverse("posture"))
        self.assertContains(unread, NotRead.HEAD)
        self.assertContains(unread, "Connect GitHub App")

        project = Project.objects.create(name="Alpha", slug="alpha", repository_url="https://github.com/example/alpha")
        store(private=True, access=kept(), variables=[])
        response = self.client.get(reverse("posture"))

        self.assertIn(project.get_absolute_url(), hrefs(response))
        self.assertFalse(select(response, "data-attention-title"))


def pin(uses: str, sha: str = "a" * 40) -> dict[str, str]:
    action, _, ref = uses.rpartition("@")
    return {"path": ".github/workflows/ci.yml", "uses": uses, "action": action, "ref": ref, "sha": sha}


class PostureHelpTests(TestCase):
    def runs(self, key: str, **record) -> list[str]:
        """Each command offered to meet a check example/alpha, read as ``record``, does not."""

        store(private=True, **{"access": kept(), "variables": [], **record})
        item = {finding_key(item): item for item in raised(PROJECTS)}[f"finding:github-posture::{key}"]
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
