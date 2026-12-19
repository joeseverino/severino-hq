"""A repository of playbooks checks its own checkout with the scan and the
judgment HQ's adoption runs, so the check refuses what adoption would: a
change refused once its play asserts nothing after its work. Ansible's answers
(each role's argument spec, the modules it ships) are fixed here."""

import tempfile
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase, tag
lazy import yaml

from hq_runner.ansible import entry_point
from hq_runner.tests import fakes
from hq_runner.tests.remote import Remote
from tools.dev.scratch_automation import playbook_files
from tools.pipeline.check_playbooks import check, checkout

SIDECAR = """\
id: example.apply
target_kinds: [machine]
effect: infrastructure_change
privilege: example.deploy
timeout_seconds: 600
retry: safe
recovery: [Run it again for the same revision.]
inputs:
  revision: {pattern: "^[0-9a-f]{40}$", max_length: 40}
"""
APPLY = """\
- name: Apply a revision
  hosts: all
  pre_tasks:
    - name: Require the unit to load
      ansible.builtin.assert: {that: [true]}
  roles: [apply]
  post_tasks:
    - name: Require every app proven at the revision
      ansible.builtin.assert: {that: [true]}
"""
ROLE = "- name: Ask the host\n  ansible.builtin.command: {argv: [/usr/bin/true]}\n"


def _spec(_role: str, *_: Path) -> dict[str, Any]:
    return {"options": {"revision": {"required": True, "type": "str", "description": "The commit to apply."}}}


class CheckPlaybooksTests(SimpleTestCase):
    def refused(self, apply: str) -> tuple[str, ...]:
        with tempfile.TemporaryDirectory() as directory:
            remote = Remote(Path(directory))
            remote.commit(
                {
                    "playbooks/apply.hq.yml": SIDECAR,
                    "playbooks/apply.yml": apply,
                    "roles/apply/tasks/main.yml": ROLE,
                }
            )
            known = frozenset({"ansible.builtin.assert", "ansible.builtin.command"})
            return check(checkout(remote.path), role_spec=_spec, modules=lambda: known)

    def test_a_change_that_asserts_after_its_work_is_adopted(self):
        self.assertEqual(self.refused(APPLY), ())

    def test_a_change_that_asserts_nothing_after_its_work_is_refused(self):
        silent = APPLY.split("  post_tasks:", maxsplit=1)[0]

        (said,) = self.refused(silent)

        self.assertTrue(said.startswith("playbooks/apply.hq.yml: "), said)

    @tag("source")
    def test_the_development_servers_playbooks_are_adopted(self):
        """The playbooks the worker beside a development server scans, committed
        as its watcher commits them, each role's spec read from its
        meta/argument_specs.yml as ansible-doc reads it."""

        def spec(role: str, _playbook_dir: Path, project_dir: Path) -> Any:
            declared = yaml.safe_load((project_dir / "roles" / role / "meta" / "argument_specs.yml").read_text())
            return entry_point(role, {role: {"entry_points": declared["argument_specs"]}})

        with tempfile.TemporaryDirectory() as directory:
            remote = Remote(Path(directory))
            remote.commit(playbook_files())
            refused = check(checkout(remote.path), role_spec=spec, modules=fakes.modules)

        self.assertEqual(refused, ())
