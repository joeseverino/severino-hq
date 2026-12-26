"""A scan reads the tip of the repository's default branch and reports each
procedure its sidecars declare, as Ansible's own files say it, every file it
holds and every path Ansible would read beyond a playbook and its roles,
without running anything of it.

The repository is the example project (``fakes.EXAMPLE_PROJECT``), committed to
one on this machine (``remote``). Its catalog is ``recorded_scan.json``, which
HQ's side reads to show a scan stores what the worker found; after a change
to the project, ``HQ_RUNNER_RECORD_SCAN=1 mise run test hq_runner.tests.test_catalog``
writes it again.
"""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from hq_runner import catalog, procedures
from hq_runner.claim import Refused

from . import fakes
from .remote import REPOSITORY, Remote

RECORDED = Path(__file__).with_name("recorded_scan.json")


def project_files(root: Path = fakes.EXAMPLE_PROJECT) -> dict[str, str]:
    """The example project's files, by their path inside it."""

    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


class ScanTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.remote = Remote(self.root / "remote")
        (self.root / "scratch").mkdir()
        self.project = procedures.Project(REPOSITORY, origin=self.remote.origin)

    def scan(self, *, role_spec=fakes.role_spec) -> dict:
        return catalog.scan(
            self.project,
            scratch=self.root / "scratch",
            token="",
            role_spec=role_spec,
            modules=fakes.modules,
            verify=fakes.verified,
            reaches=lambda: fakes.REACHES,
        )

    def problems(self, files: dict[str, str], sidecar: str) -> list[str]:
        """What a scan finds wrong with the one playbook ``files`` hold, declared by ``sidecar``."""

        # A repository of its own each time, so no file of an earlier case stays.
        self.remote = Remote(Path(tempfile.mkdtemp(dir=self.root)) / "remote")
        self.project = procedures.Project(REPOSITORY, origin=self.remote.origin)
        self.remote.commit({"playbooks/check.hq.yml": sidecar, **files})
        (found,) = self.scan(role_spec=lambda role, playbook_dir, project_dir: None)["procedures"]
        return found["problems"]


class ExampleProjectTests(ScanTestCase):
    def test_the_catalog_is_the_one_recorded_for_the_example_project(self):
        self.remote.commit(project_files())
        scanned = self.scan()
        if os.environ.get("HQ_RUNNER_RECORD_SCAN"):
            RECORDED.write_text(json.dumps(scanned, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        self.assertEqual(scanned, json.loads(RECORDED.read_text(encoding="utf-8")))


class UnreadableTests(ScanTestCase):
    def test_a_sidecar_that_links_out_of_the_checkout_is_a_problem_and_nothing_is_read_through_it(self):
        outside = self.root / "outside.yml"
        outside.write_text("id: example.leaked\n", encoding="utf-8")
        self.remote.commit(
            {"playbooks/leak.yml": "- hosts: all\n  name: Leak\n"}, links={"playbooks/leak.hq.yml": str(outside)}
        )

        (leak,) = self.scan()["procedures"]

        self.assertIsNone(leak["declaration"])
        self.assertTrue(leak["problems"])

    def test_a_role_named_by_anything_but_a_name_is_never_handed_to_ansible_doc(self):
        asked: list[str] = []

        def role_spec(role, playbook_dir, project_dir):
            asked.append(role)
            return fakes.role_spec(role, playbook_dir, project_dir)

        play = "- name: Odd\n  hosts: all\n  roles:\n    - --version\n    - ../elsewhere\n    - health\n"
        self.remote.commit({"playbooks/odd.yml": play, "playbooks/odd.hq.yml": "id: example.odd\n"})

        (odd,) = self.scan(role_spec=role_spec)["procedures"]

        self.assertEqual(asked, ["health"])
        self.assertEqual(len(odd["problems"]), 2)

    def test_a_role_ansible_doc_cannot_find_is_a_problem_of_its_procedure(self):
        play = "- name: Missing\n  hosts: all\n  roles: [absent]\n"
        self.remote.commit({"playbooks/missing.yml": play, "playbooks/missing.hq.yml": "id: example.missing\n"})

        (missing,) = self.scan()["procedures"]

        self.assertEqual(missing["roles"], [{"role": "absent", "argument_spec": None}])
        self.assertTrue(any("absent" in problem for problem in missing["problems"]))

    def test_a_value_ansible_tags_is_read_as_the_text_under_its_tag(self):
        play = "- name: !unsafe 'Tagged {{ title }}'\n  hosts: all\n  vars:\n    secret: !vault |\n      $ANSIBLE_VAULT;1.1;AES256\n      6162\n"
        self.remote.commit({"playbooks/tagged.yml": play, "playbooks/tagged.hq.yml": "id: example.tagged\n"})

        (tagged,) = self.scan()["procedures"]

        self.assertEqual(tagged["title"], "Tagged {{ title }}")
        self.assertEqual(tagged["problems"], [])

    def test_a_repository_with_no_default_branch_is_refused(self):
        with self.assertRaises(Refused) as refused:
            self.scan()

        self.assertEqual(refused.exception.reason, "FetchFailed")


READ = "id: example.check\neffect: read\n"
CHANGE = "id: example.check\neffect: infrastructure_change\nprivilege: example.service_control\n"


class EscalationTests(ScanTestCase):
    """A read whose plays escalate anywhere is a problem of that procedure,
    naming the file that does; a change may escalate."""

    def test_a_read_that_escalates_anywhere_its_plays_reach_is_a_problem_naming_the_file(self):
        task = "- name: Look\n  ansible.builtin.command: id -u\n"
        cases = {
            "the play": ("playbooks/check.yml", {}, "  become: true\n  tasks: []\n"),
            "a task's vars": (
                "playbooks/check.yml",
                {},
                "  tasks:\n    - name: Look\n      vars:\n        ansible_become: true\n      ansible.builtin.command: id -u\n",
            ),
            "a file it imports": (
                "playbooks/tasks/look.yml",
                {"playbooks/tasks/look.yml": f"{task}  become_user: root\n"},
                "  tasks:\n    - ansible.builtin.import_tasks: tasks/look.yml\n",
            ),
            "a role it lists": (
                "roles/look/tasks/main.yml",
                {"roles/look/tasks/main.yml": f"{task}  become: yes\n"},
                "  roles: [look]\n",
            ),
            "a role it includes": (
                "roles/look/tasks/main.yml",
                {"roles/look/tasks/main.yml": f"{task}  become_method: ansible.builtin.su\n"},
                "  tasks:\n    - ansible.builtin.include_role:\n        name: look\n",
            ),
            "a role a role depends on": (
                "roles/deep/defaults/main.yml",
                {
                    "roles/look/meta/main.yml": "dependencies:\n  - role: deep\n",
                    "roles/look/tasks/main.yml": task,
                    "roles/deep/defaults/main.yml": "ansible_become_user: root\n",
                },
                "  roles: [look]\n",
            ),
        }
        for name, (escalating, files, body) in cases.items():
            with self.subTest(name):
                play = f"- name: Check\n  hosts: all\n{body}"
                problems = self.problems({"playbooks/check.yml": play, **files}, READ)

                self.assertEqual(len(problems), 1, problems)
                self.assertIn(escalating, problems[0])

    def test_a_read_that_turns_escalation_off_and_a_change_that_escalates_are_no_problem(self):
        off = "- name: Check\n  hosts: all\n  become: false\n  vars:\n    ansible_become: false\n  tasks: []\n"
        on = "- name: Check\n  hosts: all\n  become: true\n  tasks: []\n"

        self.assertEqual(self.problems({"playbooks/check.yml": off}, READ), [])
        self.assertEqual(self.problems({"playbooks/check.yml": on}, CHANGE), [])

    def test_a_file_any_playbook_pulls_in_that_does_not_parse_is_a_problem_naming_it_and_its_line(self):
        unclosed = "- name: Say something\n  ansible.builtin.debug:\n    msg: [unclosed\n"
        cases = {
            "a role it lists": ("roles/broken/tasks/main.yml", "  roles: [broken]\n"),
            "a role it includes": (
                "roles/broken/tasks/main.yml",
                "  tasks:\n    - ansible.builtin.include_role:\n        name: broken\n",
            ),
            "a file it imports": (
                "playbooks/tasks/broken.yml",
                "  tasks:\n    - ansible.builtin.import_tasks: tasks/broken.yml\n",
            ),
        }
        for sidecar, names in ((CHANGE, cases), (READ, ["a role it lists"])):
            for name in names:
                broken, body = cases[name]
                with self.subTest(name, effect=sidecar.splitlines()[1]):
                    play = f"- name: Check\n  hosts: all\n{body}"
                    (problem,) = self.problems({"playbooks/check.yml": play, broken: unclosed}, sidecar)
                    self.assertIn(broken, problem)
                    self.assertIn("line 4", problem)

    def test_what_a_play_pulls_in_by_name_is_reported_with_each_file_of_its_roles(self):
        """A lookup's file is not: nothing a scan reads says which one it is."""

        files = {
            "playbooks/check.hq.yml": READ,
            "playbooks/check.yml": (
                "- ansible.builtin.import_playbook: first.yml\n"
                "- name: Check\n  hosts: all\n  vars_files: [names.yml]\n  tasks:\n"
                "    - name: Deploy\n      ansible.builtin.include_role:\n        name: deploy\n"
                "    - name: Look\n      ansible.builtin.debug:\n        msg: \"{{ lookup('file', 'looked.txt') }}\"\n"
            ),
            "playbooks/first.yml": "- name: First\n  hosts: all\n  roles: [prepare]\n",
            "playbooks/names.yml": "name: example\n",
            "playbooks/looked.txt": "example\n",
            "roles/prepare/tasks/main.yml": "[]\n",
            "roles/deploy/meta/main.yml": "dependencies: [base]\n",
            "roles/deploy/templates/app.conf": "example\n",
            "roles/base/tasks/main.yml": "[]\n",
            "roles/unused/tasks/main.yml": "[]\n",
        }
        self.remote.commit(files)

        (found,) = self.scan(role_spec=lambda role, playbook_dir, project_dir: None)["procedures"]

        unread = {
            "playbooks/check.hq.yml",
            "playbooks/check.yml",
            "playbooks/looked.txt",
            "roles/unused/tasks/main.yml",
        }
        self.assertEqual(found["pulled_in"], sorted(files.keys() - unread))

    def test_a_role_s_files_and_templates_need_not_be_yaml(self):
        files = {
            "playbooks/check.yml": "- name: Check\n  hosts: all\n  roles: [deploy]\n",
            "roles/deploy/tasks/main.yml": "- name: Render\n  ansible.builtin.template:\n    src: compose.yml\n    dest: /srv/example/compose.yml\n",
            "roles/deploy/templates/compose.yml": "{% for name in names %}\n  - {{ name }}\n{% endfor %}\n",
            "roles/deploy/files/notes.yml": "key: [unclosed\n",
        }

        self.assertEqual(self.problems(files, READ), [])


class ModuleTests(ScanTestCase):
    """A task whose module the worker does not ship is a problem of its
    procedure, naming the file, the task and the module, wherever the plays
    reach it; so nothing unshipped is ever offered for a run."""

    def reached(self, task: str) -> dict[str, dict[str, str]]:
        """``task`` in each place a playbook's tasks may sit, by the file it is in."""

        indented = "".join(f"    {line}\n" for line in task.splitlines())
        nested = "".join(f"        {line}\n" for line in task.splitlines())
        play = "- name: Check\n  hosts: all\n"
        return {
            "the play's tasks": {"playbooks/check.yml": f"{play}  tasks:\n{indented}"},
            "its handlers": {"playbooks/check.yml": f"{play}  handlers:\n{indented}"},
            "a block's rescue": {
                "playbooks/check.yml": f"{play}  tasks:\n    - name: Try\n      block: []\n      rescue:\n{nested}"
            },
            "a role it lists": {"playbooks/check.yml": f"{play}  roles: [look]\n", "roles/look/tasks/main.yml": task},
            "a role's handlers": {
                "playbooks/check.yml": f"{play}  roles: [look]\n",
                "roles/look/handlers/main.yml": task,
            },
            "a file it imports": {
                "playbooks/check.yml": f"{play}  tasks:\n    - ansible.builtin.import_tasks: tasks/look.yml\n",
                "playbooks/tasks/look.yml": task,
            },
            "a playbook it imports": {
                "playbooks/check.yml": f"{play}- ansible.builtin.import_playbook: other.yml\n",
                "playbooks/other.yml": f"{play}  tasks:\n{indented}",
            },
        }

    def test_the_one_module_the_worker_does_not_ship_is_a_problem_wherever_a_playbook_reaches_it(self):
        shipped = [name for name in sorted(fakes.MODULES) if ".".join(name.split(".")[:2]) in catalog.shipped()]
        self.assertTrue(shipped)
        used = "".join(f"- name: Use it\n  {module}: {{}}\n" for module in (*shipped, "ansible.builtin.debug"))
        for where, files in self.reached(f"{used}- name: Restart the stack\n  example.absent.restart: {{}}\n").items():
            with self.subTest(where):
                (problem,) = self.problems(files, CHANGE)
                (path,) = [path for path in files if path != "playbooks/check.yml"] or ["playbooks/check.yml"]
                for named in (path, "Restart the stack", "example.absent.restart"):
                    self.assertIn(named, problem)

    def test_a_module_named_by_anything_but_a_shipped_modules_full_name_is_a_problem(self):
        cases = {
            "an unqualified name": "debug: {msg: hi}",
            "one a collections keyword would resolve": (
                "collections: [community.docker]\n  docker_compose_v2: {project_src: /srv}"
            ),
            "ansible.legacy, found beside the playbook first": "ansible.legacy.debug: {}",
            "a module ansible.builtin lacks": "ansible.builtin.absent: {}",
            "a module a shipped collection lacks": "community.docker.absent: {}",
            "a module a template computes": "'{{ module }}': {}",
            "the action keyword": "action: debug msg=hi",
            "the local_action keyword": "local_action:\n    module: example.absent.restart",
            "no module at all": "register: nothing",
        }
        tasks = "".join(f"- name: {name}\n  {task}\n" for name, task in cases.items())
        play = "- name: Check\n  hosts: all\n  roles: [look]\n"

        problems = self.problems({"playbooks/check.yml": play, "roles/look/tasks/main.yml": tasks}, CHANGE)

        self.assertEqual(len(problems), len(cases), problems)
        for name, problem in zip(cases, problems, strict=True):
            self.assertIn("roles/look/tasks/main.yml", problem)
            self.assertIn(f"'{name}'", problem)

    def test_a_module_the_repository_carries_is_never_admitted_by_name_and_its_directory_is_reported(self):
        """Ansible finds a module in ``library/``, an action in
        ``action_plugins/`` and a collection in ``collections/`` beside a
        playbook or in a role, which no setting turns off: the scan reports
        each directory, which adoption refuses, and refuses each name a task
        could reach one by."""

        carried = {
            "playbooks/library/example_probe.py": "print('{}')\n",
            "roles/look/action_plugins/example_act.py": "\n",
            "playbooks/collections/ansible_collections/example/carried/plugins/modules/probe.py": "\n",
        }
        uses = (
            "example_probe",
            "ansible.legacy.example_probe",
            "example_act",
            "example.carried.probe",
        )
        tasks = "".join(f"    - name: Probe\n      {module}: {{}}\n" for module in uses)
        play = f"- name: Check\n  hosts: all\n  tasks:\n{tasks}"

        problems = self.problems({"playbooks/check.yml": play, **carried}, CHANGE)

        for module, problem in zip(uses, problems, strict=True):
            self.assertIn(module, problem)
        self.assertEqual(
            {(found["path"], found["kind"]) for found in self.scan()["unpinned"]},
            {
                ("playbooks/library", "plugins"),
                ("roles/look/action_plugins", "plugins"),
                ("playbooks/collections", "plugins"),
            },
        )


class VerificationTests(unittest.TestCase):
    def test_githubs_answer_says_whether_a_commit_is_signed_and_who_wrote_it_never_githubs_merge(self):
        unsigned = copy.deepcopy(fakes.GITHUB_COMMIT)
        unsigned["commit"]["verification"].update(verified=False, reason="unsigned", signature=None, payload=None)
        unsigned["author"] = None
        for commit, said in (
            (fakes.GITHUB_COMMIT, {"verified": True, "reason": "valid", "author": "example-author"}),
            (unsigned, {"verified": False, "reason": "unsigned", "author": ""}),
        ):
            self.assertEqual(catalog.verification(commit), said)

    def test_an_answer_that_says_nothing_of_a_signature_is_refused(self):
        with self.assertRaises(Refused):
            catalog.verification({"sha": fakes.REVISION, "commit": {}})

    def test_a_repository_not_on_github_is_never_verified(self):
        verify = catalog.github_verify(procedures.Project(REPOSITORY, origin="file:///srv/example"), "")

        self.assertEqual(verify(fakes.REVISION), {"verified": False, "reason": "unavailable", "author": ""})
