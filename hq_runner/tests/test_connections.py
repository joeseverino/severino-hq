"""A run's machines are reached only through the runner-role connection that
names each as the run's privilege profile, as the worker pins it for Ansible
above anything a playbook sets: its address, port and user, its own identity
alone and its pinned host key, with no agent, password or other key, and
nothing of any other connection in the document. A run through the read login never escalates.

The documents are written as the root renderer writes them: the shape
``controller/api/hq-connections.openapi.json`` declares, in this account's
own private file.
"""

import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

from hq_runner.ansible import LOGIN, LOGINS, PINNED, PLUGIN_PATHS, arguments, extravars, write_extravars
from hq_runner.claim import Procedure, Run
from hq_runner.connections import ConnectionsError, runner_targets

from . import fakes


class DocumentTestCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.ssh_dir = self.root / "ssh"
        self.path = self.root / "connections.json"

    def write(self, *connections: dict, schema_version: int = 2, mode: int = 0o600) -> Path:
        return fakes.write_connections(self.path, *connections, schema_version=schema_version, mode=mode)

    def targets(self) -> dict:
        return runner_targets(self.path, self.ssh_dir)


class InventoryTests(DocumentTestCase):
    def test_each_host_is_reached_as_its_runner_connection_says_and_no_other_way(self):
        run = self.bound_run(
            connections=(
                fakes.runner("app.example.com", host="192.0.2.10"),
                fakes.runner("edge.example.com", host="198.51.100.7", port="7722", user="example-ops"),
            )
        )

        logins = extravars(run)[LOGINS]
        hosts = arguments(run, self.root / "run")["inventory"]["all"]["hosts"]

        self.assertEqual(set(hosts), {"app.example.com", "edge.example.com"})
        # The inventory says only that each host is opened over ssh through
        # its own login: where to and as whom are pinned extra vars, which a
        # playbook cannot outrank.
        self.assertEqual(hosts["edge.example.com"], {"ansible_connection": "ssh", LOGIN: "edge.example.com"})
        edge = logins["edge.example.com"]
        self.assertEqual((edge["host"], edge["port"], edge["user"]), ("198.51.100.7", 7722, "example-ops"))
        self.assertEqual(edge["key"], str(self.ssh_dir / "edge.example.com-read"))
        self.assertEqual(logins["app.example.com"]["key"], str(self.ssh_dir / "app.example.com-read"))
        self.assertTrue(edge["checks_host_key"])
        self.assertLessEqual({field for field in PINNED.values() if field}, set(edge))
        words = shlex.split(edge["args"])
        options = dict(
            option.split("=", 1) for flag, option in zip(words[::2], words[1::2], strict=True) if flag == "-o"
        )
        self.assertEqual(
            options,
            {
                "UserKnownHostsFile": str(self.ssh_dir / "known_hosts"),
                "GlobalKnownHostsFile": "/dev/null",
                "StrictHostKeyChecking": "yes",
                "IdentitiesOnly": "yes",
                "IdentityAgent": "none",
                "BatchMode": "yes",
                "PasswordAuthentication": "no",
                "KbdInteractiveAuthentication": "no",
                "ForwardAgent": "no",
            },
        )

    def test_a_connection_s_shell_type_is_told_to_ansible_only_when_it_carries_one(self):
        for transport, shell in (({"shell_type": "powershell"}, "powershell"), ({}, None)):
            with self.subTest(shell=shell):
                run = self.bound_run(connections=(fakes.runner("win.example.com", **transport),))
                host = arguments(run, self.root / "run")["inventory"]["all"]["hosts"]["win.example.com"]
                self.assertEqual(host.get("ansible_shell_type"), shell)

    def bound_run(self, profile: str = "read", parameters: dict | None = None, connections: tuple = ()):
        self.write(*(connections or (fakes.runner("app.example.com", profile),)))
        found = self.targets()
        return Run(
            "11111111-2222-4333-8444-555555555555",
            2,
            "example.check",
            Procedure("0" * 40, self.root / "project", "playbooks/check.yml"),
            tuple(machine for machine, _ in found),
            {machine: target for (machine, _), target in found.items()},
            parameters or {},
            60,
            profile,
        )

    def test_only_a_run_through_a_privileges_login_leaves_escalation_to_its_playbook(self):
        # An extra var, which outranks every keyword and variable a playbook sets.
        read = self.bound_run(parameters={"service": "web", "ansible_become": True})
        self.assertIs(extravars(read)["ansible_become"], False)
        self.assertNotIn("ansible_become", extravars(self.bound_run("example.service_control", {"service": "web"})))

    def test_a_parameter_named_as_a_variable_the_worker_sets_never_reaches_ansible(self):
        # smoke:runner holds that every other parameter reaches the playbook
        # as sent, its texts untemplated.
        asked = {"service": "web", "ansible_user": "requested-user", "hq_login": "elsewhere.example.com"}
        run = self.bound_run(parameters=asked)
        private = self.root / "run"
        private.mkdir()

        write_extravars(run, private)
        written = list(private.iterdir())

        # Files ansible-runner is pointed at, which no other account reads.
        told = json.dumps(arguments(run, private))
        text = ""
        for path in written:
            self.assertIn(str(path), told)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text += path.read_text(encoding="utf-8")
        self.assertIn("web", text)
        self.assertNotIn("requested-user", text)
        self.assertNotIn("elsewhere", text)

    def test_ansible_reads_and_writes_only_where_the_run_or_its_worker_keeps_things(self):
        """Neither the project nor a home directory brings a configuration, a
        plugin or a collection of its own, and only its roles are searched."""

        private = self.root / "run-example"
        found = arguments(self.bound_run(), private)
        envvars = found["envvars"]

        self.assertTrue(Path(envvars["ANSIBLE_CONFIG"]).is_file())
        kept = ("ANSIBLE_CONFIG", "ANSIBLE_HOME", "ANSIBLE_LOCAL_TEMP", "ANSIBLE_SSH_CONTROL_PATH_DIR", *PLUGIN_PATHS)
        for name in kept:
            self.assertTrue(Path(envvars[name]).is_relative_to(private), name)
            self.assertNotIn(":", envvars[name], name)
        shipped = str(Path(sys.prefix, "share", "ansible", "collections"))
        for name, value in (
            ("ANSIBLE_ROLES_PATH", str(self.root / "project" / "roles")),
            ("ANSIBLE_COLLECTIONS_PATH", shipped),
            ("ANSIBLE_COLLECTIONS_SCAN_SYS_PATH", "False"),
            ("ANSIBLE_HOST_KEY_CHECKING", "True"),
        ):
            self.assertEqual(envvars[name], value, name)
        self.assertEqual(found["timeout"], 60)


class DocumentTests(DocumentTestCase):
    def test_a_machine_is_reached_through_its_runner_connections_alone_one_a_profile(self):
        dns = {"ref": "dns", "provider": "cloudflare", "manages": False}
        self.write(
            fakes.runner("app.example.com", user="example-read"),
            fakes.runner("app.example.com", "example.service_control", user="example-change"),
            fakes.connection("edge.example.com"),
            fakes.connection("caddy.example.com", role="caddy"),
            {**dns, "store": {"vault": "Example", "item": "dns"}, "api_token": {"api_token": "example-token"}},
        )

        found = self.targets()

        self.assertEqual(
            {login: target.user for login, target in found.items()},
            {
                ("app.example.com", "read"): "example-read",
                ("app.example.com", "example.service_control"): "example-change",
            },
        )
        self.assertEqual(len({target.identity for target in found.values()}), 2)

    def test_a_connection_that_names_no_one_usable_login_reaches_nothing(self):
        app = {"role": "runner", "machine": "app.example.com", "profile": "read"}
        for case, connections in (
            ("no machine", [fakes.connection("a", role="runner")]),
            ("no profile", [fakes.connection("a", role="runner", machine="app.example.com")]),
            ("no profile's name", [fakes.connection("a", **{**app, "profile": "Read Only"})]),
            ("a machine and profile two share", [fakes.connection("a", **app), fakes.connection("b", **app)]),
            (
                "a ref two share",
                [fakes.connection("a", **app), fakes.connection("a", **{**app, "machine": "b.example.com"})],
            ),
            ("a host that is an option", [fakes.runner("app.example.com", host="-oProxyCommand=true")]),
            ("no port", [fakes.runner("app.example.com", port="0")]),
            ("a user that is a command", [fakes.runner("app.example.com", user="root;true")]),
            ("a ref that leaves its directory", [fakes.connection("../escape", **app)]),
        ):
            with self.subTest(case):
                self.write(*connections)
                self.assertEqual(self.targets(), {})

    def test_a_document_another_account_can_read_of_another_version_or_a_link_is_refused(self):
        for options in ({"mode": 0o644}, {"schema_version": 1}):
            with self.subTest(**options), self.assertRaises(ConnectionsError):
                self.write(fakes.runner("app.example.com"), **options)
                self.targets()
        real = self.write(fakes.runner("app.example.com"))
        linked = self.root / "linked.json"
        linked.symlink_to(real)
        with self.assertRaises(ConnectionsError):
            runner_targets(linked, self.ssh_dir)
