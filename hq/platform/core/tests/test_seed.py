"""seed makes a new database a named data set, owned by the operator it signs up, and only there."""

import os
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import authenticate, get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase

from hq.domains.projects.models import Project
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media


def seed(name: str, **options) -> str:
    out = StringIO()
    with throwaway_media(), mock.patch.dict(os.environ, {"DJANGO_SUPERUSER_PASSWORD": "an-example-password"}):
        call_command("seed", name, owner="operator", stdout=out, **options)
    return out.getvalue()


class SeedTests(TestCase):
    def setUp(self):
        def plant(owner):
            Project.objects.create(name=f"Example of {owner}", slug="example")

        shown = seeds.Seed(plant, frozendict(SEVERINO_POSTURE="advanced"))
        self.enterContext(mock.patch.dict(seeds.SEEDS, {"example-set": shown}))

    def test_the_operator_owns_the_set_and_its_settings_are_written_for_a_server(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / "seed.env"

            said = seed("example-set", env_file=env_file)

            self.assertEqual(env_file.read_text(), "SEVERINO_POSTURE=advanced\n")
        self.assertIn("projects.Project (1)", said)
        self.assertTrue(Project.objects.filter(name="Example of operator").exists())
        self.assertTrue(authenticate(username="operator", password="an-example-password").is_superuser)
        self.assertEqual(get_user_model().objects.count(), 1)

    def test_a_database_that_holds_a_record_is_refused_and_left_as_it_was(self):
        Project.objects.create(name="Already here", slug="already-here", category="homelab", status="active")

        with self.assertRaisesMessage(CommandError, "projects.Project (1)"):
            seed("example-set")

        self.assertEqual(Project.objects.get().slug, "already-here")
        self.assertFalse(get_user_model().objects.exists())
