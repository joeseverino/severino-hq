"""What the pipeline promises: least privilege, sealed logs, releases only from main, and every pin watched.

lint:workflows runs arbitre and zizmor, which hold what any workflow should:
actions pinned to a commit with its version beside it, none mise.lock's tools
stand in for, every job's timeout, no persisted checkout credentials, no
expression expanded into a script, no dangerous trigger, no App token with
every permission. These hold HQ's own promises, read through a YAML parser.
"""

import json
import re
import subprocess
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from django.test import SimpleTestCase, tag

from tests.mise_tasks import body, mise_tasks, runs

ROOT = Path(__file__).resolve().parents[4]
WORKFLOWS = ROOT / ".github" / "workflows"
ADMIT = ROOT / ".github" / "actions" / "admit-plugin" / "action.yml"
# The actions every job that reads the extensions, or seals what it withheld, calls.
READER = ".github/actions/extension-reader"
SEAL = ".github/actions/seal-withheld"
MINT = "actions/create-github-app-token@"

type Node = dict[str, Any]


def workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml"))


def composite_actions() -> list[Path]:
    return sorted((ROOT / ".github" / "actions").glob("*/action.yml"))


def sources() -> list[Path]:
    return [*workflows(), *composite_actions()]


def load(path: Path) -> Node:
    # The image's suite collects this module without PyYAML, and discovery
    # reads every name a module binds, which would resolve a lazy import.
    import yaml

    return yaml.safe_load(path.read_text())


def workflow(name: str) -> Node:
    return load(WORKFLOWS / name)


def triggers(document: Node) -> Node:
    """A workflow's ``on:``, which YAML 1.1, PyYAML's dialect, reads as the key true."""
    return document[True]


def jobs(document: Node) -> dict[str, Node]:
    return document["jobs"]


def steps(node: Node) -> list[Node]:
    """A job's steps, or a composite action's; a job that calls a workflow has none."""
    return node["runs"]["steps"] if "runs" in node else node.get("steps", [])


def every_step(path: Path) -> list[Node]:
    """Every step of a workflow or a composite action."""
    document = load(path)
    return steps(document) if "runs" in document else [step for job in jobs(document).values() for step in steps(job)]


def all_jobs() -> list[tuple[str, str, Node]]:
    """Every job of every workflow, as (workflow, job id, job)."""
    return [(path.name, name, job) for path in workflows() for name, job in jobs(load(path)).items()]


def uses(node: Any) -> list[str]:
    """Every ``uses:`` beneath a node: a step's action, a job's reusable workflow."""
    if isinstance(node, list):
        return [found for each in node for found in uses(each)]
    if not isinstance(node, dict):
        return []
    own = [node["uses"]] if isinstance(node.get("uses"), str) else []
    return own + [found for key, value in node.items() if key != "uses" for found in uses(value)]


def needed(job: Node) -> set[str]:
    """The job ids a job's ``needs:`` names."""
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def upstream(name: str, needs: dict[str, set[str]]) -> set[str]:
    """Every job ``name`` waits on, directly or through another."""
    seen: set[str] = set()
    pending = list(needs.get(name, ()))
    while pending:
        job = pending.pop()
        if job not in seen:
            seen.add(job)
            pending.extend(needs.get(job, ()))
    return seen


def condition(node: Node) -> str:
    """A job's or step's ``if:``; empty when it has none."""
    return str(node.get("if", ""))


def code(text: str) -> str:
    """The text without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))


def script(step: Node) -> str:
    """A step's ``run:`` script, without its comment lines."""
    return code(step.get("run", ""))


def text(node: Any) -> str:
    """Every key and string beneath a node, one per line: what a step names anywhere in it."""
    if isinstance(node, dict):
        return "\n".join(f"{key}\n{text(value)}" for key, value in node.items())
    if isinstance(node, list):
        return "\n".join(text(each) for each in node)
    return code(node) if isinstance(node, str) else ""


def label(step: Node) -> str:
    return step.get("name") or step.get("uses") or (step.get("run", "").splitlines() or ["a step"])[0]


BROWSER_SETUP = "setup:browser"


def step_tasks(step: Node) -> list[re.Pattern[str]]:
    """The tasks a step runs, each as a pattern: a ``$NAME`` is read from the
    step's ``env:``, where a ``${{ }}`` expression stands for any text."""
    found = []
    for task in re.findall(r"mise run\s+(?:-\S+\s+)*(\S+)", script(step)):
        name = task.strip("'\"")
        if name.startswith("$"):
            name = str(step.get("env", {}).get(name.strip("${}"), name))
        parts = re.split(r"\$\{\{.*?\}\}", name)
        found.append(re.compile(".*".join(re.escape(part) for part in parts)))
    return found


def needs_a_browser(task: dict[str, Any]) -> bool:
    # A dependency given with arguments is listed as [name, *arguments]; a task
    # run as a step, as {"task": name, ...}.
    depends = {each if isinstance(each, str) else each[0] for each in task["depends"]}
    steps = {each["task"] for each in task["run"] if isinstance(each, dict) and "task" in each}
    return BROWSER_SETUP in depends | steps


def locked_version(package: str) -> str:
    """The version uv.lock pins for ``package``."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    (version,) = [entry["version"] for entry in lock["package"] if entry["name"] == package]
    return version


def container_image(job: Node) -> str:
    container = job.get("container", "")
    return container if isinstance(container, str) else container.get("image", "")


@tag("source")
class BrowserInstallTests(SimpleTestCase):
    def test_every_job_that_runs_a_browser_gate_runs_in_the_playwright_image_the_lock_pins(self):
        """A job installs no browser only while the image carries the Playwright
        release uv.lock pins, on the runner's own Ubuntu release, whose libraries
        setup-python's Python links against. macOS takes no container, so its
        jobs download that release (setup:browser)."""
        tasks = mise_tasks()
        gates = {name for name, task in tasks.items() if name != BROWSER_SETUP and needs_a_browser(task)}
        codenames = {"ubuntu-24.04": "noble", "ubuntu-26.04": "resolute"}
        checked = 0
        for path, name, job in all_jobs():
            ran = {task for step in steps(job) for task in tasks if any(p.fullmatch(task) for p in step_tasks(step))}
            if not gates & ran or str(job.get("runs-on")).startswith("macos-"):
                continue
            checked += 1
            with self.subTest(workflow=path, job=name):
                self.assertIn(job.get("runs-on"), codenames)
                codename = codenames[job["runs-on"]]
                image = f"mcr.microsoft.com/playwright/python:v{locked_version('playwright')}-{codename}"
                self.assertRegex(container_image(job), rf"^{re.escape(image)}@sha256:[0-9a-f]{{64}}$")
        self.assertGreater(checked, 1)


def toolchain() -> dict[str, str]:
    """``tools/pipeline/toolchain.env``, read as the shell reads it."""
    text = (ROOT / "tools" / "pipeline" / "toolchain.env").read_text()
    return {key: value.strip('"') for key, value in re.findall(r"(?m)^([A-Z_]+)=(.*)$", text)}


@tag("source")
class PythonVersionTests(SimpleTestCase):
    def test_what_cannot_read_the_python_versions_is_held_to_them(self):
        """The first, oldest, is the one the images run and the floor of
        requires-python, where ruff and mypy take their target."""

        versions = toolchain()["PYTHON_VERSIONS"].split()
        readme = (ROOT / "README.md").read_text()
        reusable = triggers(workflow("plugin-checks.yml"))["workflow_call"]["inputs"]["python-versions"]
        for where, said in (
            ("the README's badge", re.search(r"badge/python-(.*?)-blue", readme)[1].split("%20%7C%20")),
            ("ci.yml", jobs(workflow("ci.yml"))["test"]["strategy"]["matrix"]["python"]),
            ("plugin-checks.yml", json.loads(reusable["default"])),
        ):
            with self.subTest(where):
                self.assertEqual(said, versions)

        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertRegex(project["requires-python"], rf"^>={re.escape(versions[0])}(,|$)")
        images = [(ROOT / path).read_text() for path in ("Dockerfile", "composition/Dockerfile")]
        named = [re.findall(r"(?m)^FROM python:(\d+\.\d+)-", image) for image in images]
        for found in (*named, re.findall(r"on Python (\d+\.\d+)", readme)):
            self.assertEqual(set(found), {versions[0]})


@tag("source")
class JobConditionTests(SimpleTestCase):
    def test_a_job_after_a_skippable_job_names_its_status_check(self):
        """A bare ``if:`` also requires every job upstream to have succeeded, so one
        skipped by its own condition (a push-only job) silently skips this one too."""
        checked = 0
        for path in workflows():
            found = jobs(load(path))
            needs = {name: needed(job) for name, job in found.items()}
            skippable = {name for name, job in found.items() if condition(job)}
            for name, job in found.items():
                expression = condition(job)
                if not expression or re.search(r"\b(always|cancelled|success|failure)\(\)", expression):
                    continue
                checked += 1
                with self.subTest(workflow=path.name, job=name):
                    self.assertEqual(upstream(name, needs) & skippable, set())
        self.assertGreater(checked, 1)


LEVELS = {"read": 1, "write": 2, "admin": 3}


def asked(mint: Node) -> dict[str, str]:
    """The permissions a ``create-github-app-token`` step asks for."""
    given = mint["with"].items()
    return {name.removeprefix("permission-"): str(level) for name, level in given if name.startswith("permission-")}


@tag("source")
class LeastPrivilegeTests(SimpleTestCase):
    def setUp(self):
        self.actions = [action for path in sources() for action in every_step(path)]

    def test_every_action_has_one_version_and_every_mise_install_verifies_provenance_beyond_the_lock(self):
        """With ``locked``, mise trusts a lock entry's checksum and skips the
        publisher's attestation or signature unless ``locked_verify_provenance``
        is on, so an entry edited to another artifact and its checksum installs.
        These steps hold a token for the attestation API; a lazy tool's install
        under ``mise run`` holds none."""

        pins: dict[str, set[str]] = {}
        for path in sources():
            for action in uses(load(path)):
                if match := re.fullmatch(r"([\w./-]+)@([0-9a-f]{40})", action):
                    pins.setdefault(match.group(1), set()).add(match.group(2))
        self.assertGreater(len(pins), 5)
        self.assertEqual({action: shas for action, shas in pins.items() if len(shas) > 1}, {})

        installs = [step for step in self.actions if step.get("uses", "").startswith("jdx/mise-action@")]
        self.assertTrue(installs)
        for step in installs:
            with self.subTest(step=label(step)):
                self.assertEqual(step.get("env", {}).get("MISE_LOCKED_VERIFY_PROVENANCE"), "1")

    def test_every_app_token_asks_only_for_what_the_app_declares(self):
        """The App's declaration is the one record of what it can do. zizmor
        refuses a mint that names no permission, and so asks for them all."""

        declared = json.loads((ROOT / "deploy" / "github-apps.json").read_text())["apps"]["hq"]["permissions"]
        mints = [step for step in self.actions if step.get("uses", "").startswith(MINT)]
        self.assertGreater(len(mints), 5)
        for mint in mints:
            for name, level in asked(mint).items():
                with self.subTest(step=label(mint), permission=name):
                    self.assertLessEqual(LEVELS[level], LEVELS.get(declared.get(name.replace("-", "_"), ""), 0))

    def test_no_workflow_writes_a_check_of_its_own(self):
        # A job's result is its check, and the deployment says where a commit
        # stands: the ruleset requires Ready, from GitHub Actions. The one
        # check written is on an extension's commit, the host's verdict on it,
        # by a token minted for that one other repository.
        for path, name, job in all_jobs():
            with self.subTest(workflow=path, job=name):
                self.assertNotEqual(job.get("permissions", {}).get("checks"), "write")
                for step in steps(job):
                    if "permission-checks" in step.get("with", {}):
                        self.assertNotRegex(step["with"].get("repositories", "github.repository"), r"github\.")

    def test_only_a_job_that_signs_or_publishes_or_deploys_holds_an_identity_token(self):
        # The deploy itself is the approval root takes the token for, so no other job of its workflow has one.
        # The actions whose only work is to present the job's OIDC identity.
        presenters = ("actions/deploy-pages@", "ossf/scorecard-action@")
        holders = [each for each in all_jobs() if each[2].get("permissions", {}).get("id-token") == "write"]
        self.assertTrue(holders)
        for path, name, job in holders:
            called = [(ROOT / action).read_text() for action in uses(job) if action.startswith("./.github/workflows/")]
            with self.subTest(workflow=path, job=name):
                self.assertTrue(
                    any("cosign sign" in source for source in [text(job), *called])
                    or any(action.startswith(presenters) for action in uses(job))
                    or "hq-host deploy" in text(job)
                )


@tag("source")
class ReleaseTests(SimpleTestCase):
    """Only a dispatch on main publishes and signs the image production runs."""

    def test_a_release_is_a_dispatch_on_main_and_nothing_else(self):
        defined = re.fullmatch(r"\$\{\{(.*)\}\}", workflow("compose.yml")["env"]["IS_RELEASE"])
        self.assertEqual(
            {term.strip() for term in defined[1].split("&&")},
            {"github.event_name == 'workflow_dispatch'", "github.ref == 'refs/heads/main'"},
        )

    def test_the_composition_is_pushed_and_signed_only_in_a_release_or_as_its_pull_requests(self):
        """A pull request's verified composition is pushed and signed as its
        own, which no deploy accepts, so its release can promote it."""
        gates = {"env.IS_RELEASE == 'true'", "steps.verified.outputs.image != ''"}
        opens = ("env.IS_RELEASE == 'true' &&", "github.event_name == 'pull_request' &&")
        found = steps(jobs(workflow("compose.yml"))["compose"])
        publishing = [step for step in found if re.search(r"docker push|docker-image\.sh|cosign sign\b", script(step))]
        self.assertGreaterEqual(len(publishing), 3)
        for step in publishing:
            with self.subTest(step=label(step)):
                self.assertTrue(condition(step) in gates or condition(step).startswith(opens))
                self.assertNotIn("candidate", text(step))

    def test_each_signed_image_is_attested_at_its_reference_by_the_sbom_its_scan_read(self):
        """image:trivy scans the SBOM it writes and the image's secrets, and fails on either."""

        signers = set()
        for name, job_id, job in all_jobs():
            found = steps(job)
            # An image's signature; sign-blob signs a file, which has no SBOM.
            for sign in [step for step in found if re.search(r"\bcosign sign\s", script(step))]:
                signers.add(name)
                attests = [
                    script(step)
                    for step in found
                    if re.search(r"\bcosign attest\b.*--type cyclonedx", script(step))
                    and step.get("env") == sign.get("env")
                    and condition(step) == condition(sign)
                ]
                with self.subTest(workflow=name, job=job_id, step=label(sign)):
                    self.assertTrue(attests)
                    if name == "compose.yml":
                        ran = "\n".join(script(step) for step in found)
                        for sbom, image in re.findall(r'--predicate (\S+) "\$(\w+)"', "\n".join(attests)):
                            self.assertIn(f'mise run image:trivy "${image}" --sbom {sbom}', ran)
        self.assertLessEqual({"ci.yml", "compose.yml"}, signers)

        # One command per line, its continuation lines joined to it.
        scan = re.sub(r"\\\n\s*", " ", code((ROOT / "mise-tasks" / "image" / "trivy").read_text()))
        (written,) = re.findall(r"--format cyclonedx --output (\S+)", scan)
        self.assertRegex(scan, rf"trivy sbom .*--exit-code 1 .*{re.escape(written)} \|\| failed=1")
        self.assertRegex(scan, r"--scanners secret .*--exit-code 1 .*\|\| failed=1")


# The jobs in ci.yml that gate nothing: the four cache writers, the layout report and the two verdicts.
NOT_GATES = {"build-cache", "caches", "upgrade-estate", "browser-base", "browser-changes", "ready", "release"}
# Gates Ready waits for and Release does not: code scanning holds a merge, not a release.
MERGE_ONLY = {"scan"}


# A run of ci.yml, as its event and ref.
PULL_REQUEST = {"event_name": "pull_request", "ref": "refs/pull/1/merge"}
MAIN = {"event_name": "push", "ref": "refs/heads/main"}
TRIAL = {"event_name": "push", "ref": "refs/heads/trial/example"}


def runs_on(job: Node, run: dict[str, str]) -> bool:
    """Whether a job's ``if:`` admits a run, whatever the jobs before it did:
    one of its alternatives holds no term on the event or the ref the run fails."""
    return any(
        all(
            (run[name] == value) == (operator == "==")
            for name, operator, value in re.findall(r"github\.(event_name|ref) ([!=]=) '([^']*)'", alternative)
        )
        for alternative in condition(job).split("||")
    )


def only_reads(job: Node) -> bool:
    """Whether a job holds no more than ci.yml's own read of the code: no secret, no other permission, no cache it may save."""
    return (
        job.get("permissions", {"contents": "read"}) == {"contents": "read"}
        and "cache-mode" not in job
        and not re.search(r"\bsecrets\b|github\.token", text(job))
    )


@tag("source")
class VerdictNeedsTests(SimpleTestCase):
    """A gate added to CI is one the verdicts wait for, so neither reports a pass the gate did not give."""

    def setUp(self):
        self.workflow = workflow("ci.yml")
        self.jobs = jobs(self.workflow)

    def admitted(self, run: dict[str, str]) -> set[str]:
        return {name for name, job in self.jobs.items() if runs_on(job, run)}

    def test_ready_waits_for_every_gate_and_release_for_every_gate_a_push_runs(self):
        self.assertEqual(needed(self.jobs["ready"]), set(self.jobs) - NOT_GATES)
        self.assertIn("ready", self.admitted(PULL_REQUEST))
        pushed = self.admitted(MAIN)
        self.assertIn("release", pushed)
        self.assertNotIn("ready", pushed)
        self.assertEqual(needed(self.jobs["release"]), pushed - NOT_GATES - MERGE_ONLY)

    def test_a_trial_runs_every_gate_that_only_reads_and_nothing_else(self):
        self.assertIn("trial/**", triggers(self.workflow)["push"]["branches"])
        self.assertEqual((self.workflow["permissions"], self.workflow["cache-mode"]), ({"contents": "read"}, "read"))
        reads = {name for name, job in self.jobs.items() if only_reads(job)}
        self.assertEqual(self.admitted(TRIAL), needed(self.jobs["ready"]) & reads | {"browser-changes"})
        self.assertIn("browser-changes", reads)


@tag("source")
class ExtensionsAgainstHostTests(SimpleTestCase):
    """A change cannot pass while an extension fails its checks against that
    host, and an extension's code never runs beside a credential that writes."""

    def setUp(self):
        self.jobs = jobs(workflow("extensions.yml"))
        (self.name,) = [name for name, job in self.jobs.items() if "tools/pipeline/check-extensions.sh" in text(job)]
        self.steps = steps(self.jobs[self.name])

    def test_every_listed_extension_is_checked_on_every_pull_request_it_composes(self):
        """A job of the composition, so the composition a pull request's Ready reads fails with it."""

        compose = jobs(workflow("compose.yml"))
        (caller,) = [job for job in compose.values() if job.get("uses") == "./.github/workflows/extensions.yml"]
        checks = {term.strip() for term in condition(caller).split("&&")}
        composes = {term.strip() for term in condition(compose["compose"]).split("||")}
        # The pull requests the composition builds: every one but a fork's.
        self.assertEqual(checks - composes, {"github.event_name == 'pull_request'"})
        (check,) = [step for step in self.steps if "check-extensions.sh composition-set.json" in script(step)]
        for node in (caller, self.jobs[self.name], check):
            self.assertNotIn("continue-on-error", node)

    def test_extension_code_shares_no_step_with_a_token_and_no_job_with_one_that_writes(self):
        """A dispatch can name any commit, so the most it can do is check it
        and say so on that commit: the one write is a checks token, minted in
        a job that runs no extension code."""

        ran = {
            match[0]: text(step)
            for step in self.steps
            if (match := re.search(r"check-extensions\.sh|extension-branches\.sh build", script(step)))
        }
        self.assertEqual(len(ran), 2)
        for command, said in ran.items():
            with self.subTest(command):
                self.assertNotIn("GH_TOKEN", said)
        for absent in ("docker.sock", "pip wheel"):
            self.assertNotIn(absent, ran["extension-branches.sh build"])

        for name, job in self.jobs.items():
            with self.subTest(job=name):
                self.assertNotIn("write", job["permissions"].values())
        writes = [
            (name, asked(step))
            for name, job in self.jobs.items()
            for step in steps(job)
            if step.get("uses", "").startswith(MINT) and "write" in asked(step).values()
        ]
        ((reporter, requested),) = writes
        self.assertEqual(requested, {"checks": "write"})
        self.assertNotEqual(reporter, self.name)
        self.assertNotRegex(text(self.jobs[reporter]), r"docker|check-extensions|extension-branches")


@tag("source")
class DeployTests(SimpleTestCase):
    """Production is reached through one approval, by a runner that holds nothing worth taking."""

    def setUp(self):
        self.jobs = jobs(workflow("deploy.yml"))

    def environment(self, job: str) -> Node:
        return self.jobs[job].get("environment", {})

    def test_every_job_on_the_homelab_waits_for_an_approval(self):
        homelab = [name for name, job in self.jobs.items() if "self-hosted" in job.get("runs-on", [])]
        self.assertTrue(homelab)
        needs = {name: needed(each) for name, each in self.jobs.items()}
        for name in homelab:
            with self.subTest(job=name):
                gated = {name, *upstream(name, needs)}
                self.assertTrue(any(self.environment(job).get("name") == "production" for job in gated))
        for path in workflows():
            if path.name != "deploy.yml":
                with self.subTest(workflow=path.name):
                    self.assertNotRegex(code(path.read_text()), "self-hosted|hq-host deploy")

    def test_the_runner_holds_no_registry_credential_and_verifies_nothing_root_does_not(self):
        deploying = [job for job in self.jobs.values() if "hq-host deploy" in text(job)]
        self.assertTrue(deploying)
        for job in deploying:
            self.assertNotRegex(text(job), r"cosign|\.docker/config\.json|actions/checkout")
            self.assertNotIn("contents", job.get("permissions", {}))
            self.assertIn("| sudo /usr/local/lib/severino-hq/deploy/bin/hq-host deploy ", text(job))

    def test_the_deployment_is_recorded_for_the_commit_deployed_and_no_job_records_its_own(self):
        """A job's own deployment names the commit main was at when the run started,
        and succeeds once approved: Resolve records the one for the resolved commit."""
        environments = [name for name in self.jobs if self.environment(name)]
        self.assertTrue(environments)
        for name in environments:
            with self.subTest(job=name):
                self.assertIs(self.environment(name).get("deployment"), False)
        (record,) = [step for step in steps(self.jobs["resolve"]) if '/deployments"' in script(step)]
        self.assertEqual(record["env"]["COMMIT"], "${{ steps.find.outputs.commit }}")
        self.assertRegex(script(record), r'(?s)--arg ref "\$COMMIT".*ref: \$ref')


@tag("source")
class PublicLogTests(SimpleTestCase):
    """What a composed build prints is safe to publish in a public log."""

    def setUp(self):
        self.jobs = [steps(job) for name in ("compose.yml", "extensions.yml") for job in jobs(workflow(name)).values()]
        self.steps = [step for job in self.jobs for step in job]

    def test_withheld_output_leaves_the_runner_only_sealed_to_a_post_quantum_key(self):
        ran = "\n".join(script(step) for step in self.steps)
        self.assertNotIn("manage.py test", ran)
        self.assertIn("tools/pipeline/composed-suite.sh", ran)
        sealing = every_step(ROOT / SEAL / "action.yml")
        uploads = [
            step["with"]
            for step in [*self.steps, *sealing]
            if step.get("uses", "").startswith("actions/upload-artifact@")
        ]
        # All but the verified composition's record, one digest its own step writes.
        sealed = [upload for upload in uploads if upload["name"] != "composition"]
        self.assertEqual(len(uploads) - len(sealed), 1)
        self.assertTrue(sealed)
        for upload in sealed:
            with self.subTest(upload["name"]):
                self.assertRegex(upload["path"], r"\.age$")
        self.assertRegex(toolchain()["FAILURE_LOG_RECIPIENT"], r"^age1pq1[0-9a-z]+$")

    def test_nothing_names_an_extension_before_its_names_are_masked(self):
        """tools/pipeline/tests/test_composition_set.py holds every spelling; this holds when they are masked.

        In each job that reads the set, since a mask lasts only the job. A
        variable is never masked, a step prints its ``env:``, and the build log
        prints each RUN with its build arguments expanded."""

        reading = [job for job in self.jobs if any(step.get("uses") == f"./{READER}" for step in job)]
        self.assertGreater(len(reading), 1)
        for number, job in enumerate(reading):
            (mask,) = [index for index, step in enumerate(job) if step.get("uses") == f"./{READER}"]
            speaking = r"\bgh\b|\buv\b|GH_TOKEN|docker|manage\.py"
            first = next(index for index, step in enumerate(job) if re.search(speaking, text(step)))
            with self.subTest(job=number):
                self.assertLess(mask, first)
        for step in self.steps:
            for name, value in step.get("env", {}).items():
                if re.search("DIGESTS|REFERENCES|ARGS", name):
                    with self.subTest(step=label(step), env=name):
                        self.assertNotRegex(str(value), r"^\$\{\{")
        # By name alone: a failure that printed the file would publish the workflow.
        for absent, paths in (
            ("vars.COMPOSITION_EXTENSIONS", workflows()),
            ("PLUGIN_WHEEL_DIGESTS", (WORKFLOWS / "compose.yml", ROOT / "composition" / "Dockerfile")),
        ):
            self.assertEqual([path.name for path in paths if absent in path.read_text()], [], absent)


@tag("source")
class GateReferenceTests(SimpleTestCase):
    def test_every_browser_gate_has_a_leg_and_every_leg_a_gate(self):
        """The Browser job and its macOS legs run each ``browser:*`` gate,
        whole or in shares, and a report is a job of its own; a gate with no
        leg never runs in CI, and a split gate runs each of its shares in each
        engine, 1/n through n/n, once (``shards``)."""
        ci = jobs(workflow("ci.yml"))
        gates = {
            step["env"]["GATE"]
            for job in ci.values()
            if "strategy" not in job
            for step in steps(job)
            if "GATE" in step.get("env", {})
        }
        for job in ("browser", "browser-macos"):
            (gate,) = [step for step in ci[job]["steps"] if "GATE" in step.get("env", {})]
            self.assertEqual(gate["env"].get("HQ_SHARD"), "${{ matrix.shard }}", job)
            # A split run is a gate in one engine: every key of its legs but the share.
            shares: dict[tuple, list] = {}
            for leg in ci[job]["strategy"]["matrix"]["include"]:
                gates.add(f"browser:{leg['gate']}")
                run = tuple(sorted((key, value) for key, value in leg.items() if key != "shard"))
                shares.setdefault(run, []).append(leg.get("shard"))
            for run, said in shares.items():
                whole = [None] if said == [None] else [f"{index}/{len(said)}" for index in range(1, len(said) + 1)]
                self.assertCountEqual(said, whole, (job, run))
        self.assertEqual(gates, {name for name in mise_tasks() if name.startswith("browser:")})

    def test_each_argument_a_task_declares_reaches_what_it_runs(self):
        """Once a usage is declared mise stops appending arguments to ``run``,
        so a flag neither the run nor its scripts read (as the variable mise
        sets, or through tools/task.py's reader) is dropped without a word."""
        checked = 0
        for name, task in mise_tasks().items():
            if task["file"]:
                continue
            reached = body(task) + "".join(path.read_text() for path in runs(task))
            for word in re.findall(r'(?:arg|flag)\s+"[<\[]?(?:--)?([\w-]+)', task["usage"] or ""):
                checked += 1
                read = word.replace("-", "_")
                with self.subTest(task=name, argument=word):
                    self.assertRegex(reached, rf"usage_{read}|\.(?:text|switch|repeated|given)\(\s*[\"']{read}[\"']")
        self.assertGreater(checked, 3)

    def test_a_task_declared_outside_mise_toml_names_no_file_in_its_env(self):
        """mise reads an env file, and renders ``config_root`` inside env, from the
        directory of the file that declares the task: in mise-tasks/ a
        checkout path would point beneath that directory instead."""
        elsewhere = {
            name: [entry for entry in task["env"] if entry.startswith("_.") or "config_root" in entry]
            for name, task in mise_tasks().items()
            if Path(task["config_sources"][0]) != ROOT / "mise.toml"
        }
        self.assertGreater(len(elsewhere), 10)
        self.assertEqual({name: paths for name, paths in elsewhere.items() if paths}, {})


@tag("source")
class AdmissionTests(SimpleTestCase):
    """An extension's admission: what it signs it made, and what it leaves is what Compose reads."""

    def setUp(self):
        self.steps = every_step(ADMIT)

    def test_every_evidence_id_the_policy_requires_has_a_step_that_produces_it(self):
        """Cordon's evidence step marks every id the policy lists as passed.

        So an id is true only because the step producing it ran and passed
        first: in the admission action, before the step that signs, or in
        `plugin-checks.yml`, the job an extension's admission needs. Each id
        names its producer here, by job and step id.
        """

        checks = jobs(workflow("plugin-checks.yml"))
        produced_by = {
            "plugin-contract-tests": ("test", "plugin-checks"),
            "package-tests": ("test", "plugin-checks"),
            "secret-scan": ("secret-scan", None),
            "dependency-lock": (None, "dependency-lock"),
            "dependency-audit": (None, "dependency-audit"),
            "wheel-sbom": (None, "wheel-sbom"),
        }
        policy = json.loads((ROOT / "policy" / "plugin-admission-v1.json").read_text())
        self.assertEqual(sorted(policy["required_evidence"]), sorted(produced_by))
        signs = next(index for index, step in enumerate(self.steps) if "cordon/admission/evidence" in script(step))
        for evidence, (job, step_id) in produced_by.items():
            with self.subTest(evidence=evidence):
                found = steps(checks[job]) if job else self.steps[:signs]
                if step_id:
                    (produces,) = [step for step in found if step.get("id") == step_id]
                    self.assertEqual(condition(produces), "", "a skipped step produces nothing")

        (written,) = [
            re.search(r"--output-file (\S+)", script(step))[1] for step in self.steps if step.get("id") == "wheel-sbom"
        ]
        self.assertIn(f"--sbom {written}", script(self.steps[signs]))
        (retained,) = [step for step in self.steps if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertIn(written, retained["with"]["path"].split())

    def test_the_extensions_secret_scan_is_the_hosts_task_at_the_workflows_own_commit(self):
        """An extension calls plugin-checks.yml at the host's main, so the scan
        it runs is the task beside that workflow, with gitleaks from that
        commit's mise.lock."""
        scan = steps(jobs(workflow("plugin-checks.yml"))["secret-scan"])
        (host,) = [step["with"] for step in scan if step.get("with", {}).get("path") == "host"]
        self.assertEqual(
            (host["ref"], host["repository"]), ("${{ job.workflow_sha }}", "${{ job.workflow_repository }}")
        )
        (run,) = [step for step in scan if "scan:secrets" in script(step)]
        self.assertIn('mise -C host run scan:secrets "$GITHUB_WORKSPACE"', script(run))

    def test_compose_finds_each_package_an_admission_retains_and_takes_each_input_it_dispatches(self):
        named = "\n".join(str(step.get("with", {}).get("name")) for step in self.steps)
        (kept,) = re.findall(r"(?m)^(\S+)\$\{\{ steps\.identity\.outputs\.plugin-id \}\}$", named)
        fetched = (ROOT / "tools" / "pipeline" / "admissions.sh").read_text()
        self.assertIn(f'--name "{kept}$id"', fetched)
        declared = triggers(workflow("compose.yml"))["workflow_dispatch"]["inputs"]
        (start,) = [step for step in self.steps if "gh workflow run compose.yml" in script(step)]
        dispatched = re.findall(r"-f ([a-z][a-z-]*)=", script(start))
        self.assertIn("admission-run", dispatched)
        self.assertLessEqual(set(dispatched), set(declared))

    def test_a_run_starts_the_composition_and_reports_on_its_commit_only_where_it_dispatches(self):
        reaching = [
            step
            for step in self.steps
            if re.search(r"gh workflow run|check-runs", script(step)) or step.get("uses", "").startswith(MINT)
        ]
        self.assertGreaterEqual(len(reaching), 4)
        for step in reaching:
            with self.subTest(step=label(step)):
                self.assertIn("inputs.dispatch == 'true'", condition(step))


@tag("source")
class RenovateTests(SimpleTestCase):
    """Renovate runs what its configuration names and finds every pin it is told to watch."""

    def test_every_command_the_configuration_runs_is_one_the_workflow_allows(self):
        """Renovate skips a post-upgrade command its runner does not allow, and the
        pull request then carries a version bump without what it needed."""
        config = json.loads((ROOT / ".github" / "renovate.json").read_text())
        commands = [
            command
            for rule in config["packageRules"]
            for command in rule.get("postUpgradeTasks", {}).get("commands", [])
        ]
        (global_configuration,) = [
            step["with"]["configurationFile"]
            for step in every_step(WORKFLOWS / "renovate.yml")
            if step.get("uses", "").startswith("renovatebot/github-action@")
        ]
        allowed = json.loads((ROOT / global_configuration).read_text())["allowedCommands"]
        self.assertTrue(commands)
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(any(re.search(pattern, command) for pattern in allowed))

    def test_every_custom_manager_finds_its_pin(self):
        """A file that moves without its pattern, or a line reworded under its
        match string, leaves the pin unwatched and Renovate says nothing."""
        tracked = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ":(glob)**/*"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split("\0")
        managers = json.loads((ROOT / ".github" / "renovate.json").read_text())["customManagers"]
        self.assertTrue(managers)
        for manager in managers:
            with self.subTest(manager=manager["description"]):
                patterns = manager.get("managerFilePatterns", manager.get("fileMatch", []))
                self.assertTrue(patterns)
                named: set[str] = set()
                for pattern in patterns:
                    files = {name for name in tracked if name and renovate_file_pattern_matches(pattern, name)}
                    self.assertTrue(files, f"{pattern} matches no tracked file")
                    named |= files
                for match_string in manager["matchStrings"]:
                    expression = re.compile(match_string.replace("(?<", "(?P<"))
                    self.assertTrue(
                        any(expression.search((ROOT / name).read_text()) for name in named),
                        f"{match_string} matches nothing in {sorted(named)}",
                    )


def renovate_file_pattern_matches(pattern: str, name: str) -> bool:
    """Renovate reads ``/…/`` as a regular expression and anything else as a glob."""
    if len(pattern) > 1 and pattern.startswith("/") and pattern.endswith("/"):
        return re.search(pattern[1:-1], name) is not None
    return PurePosixPath(name).full_match(pattern)
