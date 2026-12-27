"""What a preview's page keeps of the log Ansible wrote (``run_preview``, ``run_pages.diffs``)."""

from django.test import SimpleTestCase

from ..page_body import Readout, Section
from ..run_evidence import TaskOutcome
from ..run_pages import diffs
from ..run_preview import MachinePreview, Touch

ADMITTED = "example-admit: admitted a8e5f85dc2d2"
LOG = f"""{ADMITTED}

PLAY [Each host's facts] ****

PLAY [No example hosts] ****
skipping: no hosts matched

PLAY [Each host's firewall] ****

TASK [host_firewall : Read what it holds] ****
included: /srv/example/held.yml for example-01

TASK [host_firewall : Say what it holds] ****
ok: [example-01] => {{"msg": "example rules"}}

PLAY [Every host's base] ****

TASK [host_hardening : Make the folders] ****
--- before
+++ after

changed: [example-02] => (item=/etc/example.d)

TASK [Ask the example service : now] ****
changed: [example-01 -> example-02(192.0.2.2)]
fatal: [example-01]: UNREACHABLE! => {{"msg": "No route"}}

TASK [host_hardening : Load the rules] ****
included: /srv/example/rules.yml for example-01

TASK [host_hardening : Make the folders] ****
failed: [example-01] (item=/etc/example.d) => {{"msg": "Denied"}}

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-01]

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-02 -> example-01]

RUNNING HANDLER [host_hardening : Restart] ****
changed: [example-01]

PLAY RECAP ****
example-01 : ok=2 changed=2

TASKS RECAP ****
host_hardening : Make the folders ---- 1.20s
"""
# Each kind of diff Ansible's modules hand its output, over two machines.
DIFFS = """
TASK [example : Write the settings] ****
--- before: /etc/example/old.conf
+++ after: /root/.ansible/tmp/ansible-local-1/tmp1/old.conf.j2
@@ -1 +1 @@
-token=example-before
+token=example-after

changed: [example-01] => (item=old.conf)
--- before
+++ after: /srv/checkout/new.conf
@@ -0,0 +1,2 @@
+    "path": "/etc/example/not-its-name"
+    "state": "absent"

changed: [example-01] => (item=new.conf)

TASK [example : Clear what git does not hold] ****
--- before
+++ after
@@ -1,4 +1,4 @@
 {
     "path": "/etc/example/gone.conf",
-    "state": "file"
+    "state": "absent"
 }

changed: [example-01]

TASK [example : Make the folder] ****
--- before
+++ after
@@ -1,4 +1,4 @@
 {
     "path": "/etc/example.d",
-    "state": "absent"
+    "state": "directory"
 }

changed: [example-02]

TASK [example : Set a line] ****
--- before: /etc/example/old.conf (content)
+++ after: /etc/example/old.conf (content)
@@ -1 +1 @@
-a
+b

--- before: /dev/null
+++ after: /etc/apt/sources.list.d/example.list
@@ -0,0 +1 @@
+deb example

changed: [example-01]

TASK [example : Open the port] ****
--- before: /etc/example/ports.conf
+++ after: /etc/example/ports.conf
@@ -1 +1 @@
-8080
+8081

fatal: [example-01]: FAILED! => {"msg": "Denied"}

RUNNING HANDLER [example : Load it] ****
changed: [example-01 -> example-02]
"""


def _page(log: str) -> Section:
    (section,) = diffs((("example-01", tuple(log.splitlines())),))
    return section


class RunPreviewTests(SimpleTestCase):
    def test_a_step_that_changed_something_or_failed_is_one_row_wherever_its_machines_reached_it(self):
        (play,) = MachinePreview(tuple(LOG.splitlines())).plays

        self.assertEqual(play.name, "Every host's base")
        self.assertEqual(
            [(step.name, step.outcome, step.machines, step.changes) for step in play.steps],
            [
                # Two machines reached it apart, and it failed on the second.
                ("Make the folders", TaskOutcome.FAILED, ("example-01",), True),
                # Words before a colon are a role's only where they are one word.
                ("Ask the example service : now", TaskOutcome.UNREACHABLE, ("example-01",), True),
                # Each machine's run of it changed one of them, then that one ran it again.
                ("Restart", TaskOutcome.CHANGED, ("example-01",), True),
                ("Restart", TaskOutcome.CHANGED, ("example-01",), True),
            ],
        )
        self.assertEqual(play.steps[0].went[TaskOutcome.CHANGED], ("example-02",))
        # A delegated task changed the machine it ran on.
        self.assertEqual(play.steps[1].went[TaskOutcome.CHANGED], ("example-02",))

    def test_each_machine_s_files_are_named_as_added_changed_or_removed_and_a_step_with_none_by_its_name(self):
        touches = MachinePreview(tuple(DIFFS.splitlines())).touches

        self.assertEqual(
            touches,
            (
                Touch("example-01", "changes", "/etc/example/old.conf"),
                # What a new file was copied from is no name of it, nor is a line it holds.
                Touch("example-01", "runs", "Write the settings"),
                Touch("example-01", "removes", "/etc/example/gone.conf"),
                Touch("example-02", "adds", "/etc/example.d"),
                Touch("example-01", "adds", "/etc/apt/sources.list.d/example.list"),
                Touch("example-02", "runs", "Load it"),
            ),
        )

    def test_every_line_of_the_log_is_still_on_the_page(self):
        wrote = MachinePreview(tuple(LOG.splitlines()))
        kept = "\n".join((wrote.around, *(step.text for step in wrote.steps), wrote.recap))

        lost = [line for line in LOG.splitlines() if line.strip() and line.removesuffix(" ****") not in kept]
        # A play that wrote nothing draws nothing, and the recap names itself.
        self.assertEqual(lost, ["PLAY [Each host's facts] ****", "PLAY RECAP ****"])
        # What changed nothing stands in order, each play's under its header.
        order = [line for line in wrote.around.splitlines() if line.startswith(("PLAY", "TASK", ADMITTED))]
        self.assertEqual(
            order,
            [
                ADMITTED,
                "PLAY [No example hosts]",
                "PLAY [Each host's firewall]",
                "TASK [host_firewall : Read what it holds]",
                "TASK [host_firewall : Say what it holds]",
                "PLAY [Every host's base]",
                "TASK [host_hardening : Load the rules]",
            ],
        )

    def test_what_stands_around_the_steps_is_folded_and_is_the_answer_where_the_run_stopped_before_any(self):
        folds = {body.heading: body.folded for body in _page(LOG).bodies if isinstance(body, Section)}
        (said,) = _page(f"{ADMITTED}\nERROR! example-02 is not in the inventory\n").bodies

        self.assertEqual(folds, {"Other output": True, "Recap": True})
        self.assertIsInstance(said, Readout)
        self.assertIn("not in the inventory", said.text)
