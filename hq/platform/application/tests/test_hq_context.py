"""HQ as a subject: its page and its resource, from what HQ already holds."""

import uuid
from datetime import UTC, timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.models import InboundEvent, InboundOutcome, InboundSource
from hq.domains.control_plane.observations.host import REHEARSAL_KIND, REHEARSAL_PASSED, RENDER_STATUS_KIND, UNIT_KIND
from hq.platform.application.security import WEB_INTERFACE, Capability, Principal, cli_principal, web_principal
from hq.platform.core import example_estate, seeds
from hq.platform.core.example_estate.testing import as_production
from hq.platform.core.testing import declare, operator

from ..app_updates import update_said
from ..containers.running import containers
from ..containers.words import UP_TO_DATE, UPDATE_AVAILABLE
from ..github_estate_testing import check_runs
from ..hq_context import hq_context
from ..inventory_testing import store
from ..projection import projection_scope
from ..service_list import listed_service

DIGEST = "sha256:" + "a" * 64
PREVIOUS = "sha256:" + "b" * 64
# As its owner writes it, while a registry lower-cases the path of its image.
HQ = "Example/HQ"
IMAGE = f"ghcr.io/example/hq/composition@{DIGEST}"
HEAD = "c" * 40
# The pull request's head its image was composed of, a commit no branch holds.
BUILT = "9" * 40
SITE = override_settings(
    SEVERINO_SITE_HOST="hq.example.com",
    ALLOWED_HOSTS=["hq.example.com", "testserver"],
    SEVERINO_HQ_SOURCE=f"https://github.com/{HQ}",
    SEVERINO_HQ_REVISION=BUILT,
)


def stamp(age: timedelta = timedelta(0)) -> str:
    return (timezone.now() - age).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def own(*addresses):
    """This process routes from ``addresses`` and runs in the container ``app``."""

    return (
        mock.patch(
            "hq.platform.application.hq_self.host_addresses",
            return_value=frozenset({"127.0.0.1", "::1", *addresses}),
        ),
        mock.patch("hq.platform.application.request.path.own_container_id", return_value="0123456789ab"),
    )


def running(name, image, container_id=""):
    return {
        "name": name, "stack": name, "image": image, "state": "running", "status": "Up 2 days (healthy)",
        "host": "example-box", "host_address": "", "connection_ref": "example-portainer", "ports": [],
        "network_mode": "bridge", "portainer_managed": False, "id": container_id,
    }  # fmt: skip


def units(count: int = 1) -> list[dict]:
    """The web service, and ``count`` timers each starting a declared job."""

    found = [
        {
            "unit": "severino-hq-example-web.service", "load": "loaded", "file_state": "enabled",
            "active": "active", "sub": "running", "started_at": stamp(timedelta(days=1)), "read_at": stamp(),
        },
        {
            "unit": "severino-hq-job@audit.prune.service", "load": "loaded", "file_state": "static",
            "active": "inactive", "sub": "dead", "result": "success", "started_at": stamp(timedelta(hours=2)),
            "read_at": stamp(),
        },
    ]  # fmt: skip
    found.extend(
        {
            "unit": f"severino-hq-example-{index}.timer", "load": "loaded", "file_state": "enabled",
            "active": "active", "sub": "waiting", "last_trigger_at": stamp(timedelta(hours=2)),
            "next_elapse_at": stamp(timedelta(hours=-22)), "activates": "severino-hq-job@audit.prune.service",
            "read_at": stamp(),
        }
        for index in range(count)
    )  # fmt: skip
    return found


def repository(name: str = HQ, **fields) -> dict:
    """A repository as GitHub's reading reports it: by default the one HQ is built from."""

    return {
        "connection_ref": "github", "repository": name, "url": f"https://github.com/{name}",
        "default_branch": "main", "head": {"sha": HEAD}, "read_at": stamp(timedelta(hours=2)), **fields,
    }  # fmt: skip


def deployment(sha: str, digest: str = DIGEST, *, outcome: str = "live", state: str = "success") -> dict:
    """A production deployment of ``digest`` as GitHub's reading reports it, with the outcome its deploy reported."""

    image = f"ghcr.io/example/hq/composition@{digest}"
    return {"environment": "production", "sha": sha, "image": image, "state": state, "outcome": outcome}


def estate(
    *, containers: int = 0, timers: int = 1, deployed: str = HEAD, head: str = HEAD, deployments: list | None = None
) -> None:
    declare("example-box", "machine", {"name": "example-box", "addresses": ["192.0.2.44"]})
    store(
        "portainer.container",
        running("app", IMAGE, "0123456789ab"),
        *(running(f"other-{index}", "example/other:1.0.0") for index in range(containers)),
    )
    store(
        "portainer.image",
        {
            "connection_ref": "example-portainer", "host": "example-box", "id": DIGEST, "tags": [IMAGE],
            "created_at": stamp(timedelta(hours=3)), "size": 10,
            "containers": [{"container": "app", "reference": IMAGE}],
        },
        {
            "connection_ref": "example-portainer", "host": "example-box", "id": PREVIOUS,
            "tags": [f"ghcr.io/example/hq/composition@{PREVIOUS}"], "created_at": stamp(timedelta(days=2)),
            "size": 10, "containers": [],
        },
        {
            "connection_ref": "example-portainer", "host": "example-box", "id": "sha256:" + "d" * 64,
            "tags": ["example/old:1"], "created_at": stamp(timedelta(days=9)), "size": 10, "containers": [],
        },
    )  # fmt: skip
    store(
        "github.repository",
        repository(head={"sha": head}, deployments=deployments or [deployment(deployed)]),
    )
    store(UNIT_KIND, *units(timers))
    store(
        RENDER_STATUS_KIND,
        {
            "renderer": "hq", "state": "read",
            "status": {"last_attempt": {"at": stamp(), "outcome": "current"}, "last_success": {"at": stamp(), "rendered_at": stamp()}},
        },
    )  # fmt: skip


LIVE = "Live: passed its health check, and the host is its release"


RUN = f"https://github.com/{HQ}/actions/runs"


def arrive(event: str, body: dict) -> None:
    """GitHub's ``event`` of HQ's own repository, its ``body`` read as the Worker forwards it."""

    from hq.domains.control_plane.provider_adapters.github import INBOUND, PROVIDER

    from .. import cadence
    from ..report_testing import bridged

    spec, about = INBOUND[PROVIDER], {"full_name": HQ, **body.get("repository", {})}
    arrived = {
        "provider": PROVIDER, "event": event, "subject": HQ,
        "delivery_id": str(uuid.uuid4()), "received_at": stamp(),
        **spec.facts[spec.declared(event)].read({**body, "repository": about}),
    }  # fmt: skip
    with mock.patch.object(cadence, "_ring", return_value=True), TestCase.captureOnCommitCallbacks(execute=True):
        bridged("events", {"source": "worker", "events": [arrived]})


def tell(
    sha: str, state: str = "success", *, job: int = 8, said: timedelta = timedelta(0), digest: str = DIGEST,
    description: str | None = None, made: timedelta | None = None,
) -> None:  # fmt: skip
    """GitHub's deployment_status event for production's deploy of ``sha``
    by the Deploy job ``job``, said ``said`` ago (docs.github.com, webhook
    events and payloads, deployment_status), its deployment ``made`` that
    long ago. Without a ``description``, a success says its deploy went live
    and any other state says nothing."""

    log = f"{RUN}/{job}/job/{job}"
    if description is None:
        description = LIVE if state == "success" else ""
    body = {
        "action": "created",
        "deployment_status": {
            "id": job * 10 + len(state), "state": state, "description": description,
            "environment": "production", "target_url": log, "log_url": log,
            "created_at": stamp(said), "updated_at": stamp(said),
        },
        "deployment": {
            "id": job, "sha": sha, "ref": "main", "task": "deploy",
            "payload": {"image": f"ghcr.io/example/hq/composition@{digest}"}, "environment": "production",
            "created_at": stamp(made or said + timedelta(minutes=5)), "updated_at": stamp(said),
        },
    }  # fmt: skip
    arrive("deployment_status.created", body)


def tell_run(status: str, conclusion: str | None, *, said: timedelta, made: timedelta) -> None:
    """GitHub's workflow_run event for the run deploying ``HEAD`` (docs.github.com,
    webhook events and payloads, workflow_run)."""

    run = {
        "id": 8, "name": "Deploy", "head_branch": "main", "head_sha": HEAD, "event": "push", "status": status,
        "conclusion": conclusion, "html_url": f"{RUN}/8", "created_at": stamp(made), "updated_at": stamp(said),
    }  # fmt: skip
    arrive(f"workflow_run.{status}", {"action": status, "workflow_run": run})


def job(name: str, conclusion: str, *, sha: str, run: int, said: timedelta) -> dict:
    """One job's check as GitHub says it once it is told: GitHub's workflow_job
    event (docs.github.com, webhook events and payloads, workflow_job) for it
    ``said`` ago, running where it came to nothing yet. Returns it as a read lists it."""

    status = "completed" if conclusion else "in_progress"
    began, ended = stamp(said + timedelta(minutes=1)), stamp(said) if conclusion else None
    url = f"{RUN}/{run}/job/{run}1"
    body = {
        "id": run * 10 + 1, "run_id": run, "head_sha": sha, "html_url": url, "name": name, "status": status,
        "conclusion": conclusion or None, "created_at": began, "started_at": began if conclusion else stamp(said),
        "completed_at": ended,
    }  # fmt: skip
    arrive(f"workflow_job.{status}", {"action": status, "workflow_job": body})
    return {key: body[key] or "" for key in ("name", "status", "conclusion", "started_at", "completed_at")} | {
        "url": url
    }


def tell_suite(app: str, conclusion: str, *, sha: str, said: timedelta) -> None:
    """GitHub's check_suite event as ``app``'s checks of ``sha`` end (docs.github.com, webhook events and
    payloads, check_suite)."""

    suite = {
        "id": 8, "head_sha": sha, "status": "completed", "conclusion": conclusion, "created_at": stamp(said),
        "updated_at": stamp(said), "app": {"slug": app.lower().replace(" ", "-"), "name": app},
    }  # fmt: skip
    arrive("check_suite.completed", {"action": "completed", "check_suite": suite})


@SITE
class ProjectionTests(TestCase):
    def context(self, request=None):
        first, second = own("192.0.2.44")
        with first, second:
            return hq_context(request, principal=cli_principal())

    def test_a_branch_ahead_of_production_is_said(self):
        estate(deployed="e" * 40)

        found = self.context()

        self.assertTrue(found.release.behind)
        self.assertEqual(found.container.standing.update_state, UPDATE_AVAILABLE)
        # Each names the branch that is ahead, its row in attention, as the count of updates counts it.
        said = update_said(found.container)
        self.assertIn("main", found.release.standing)
        self.assertEqual((said.tone, "Main" in said), ("attention", True))

        # HQ runs that commit as its deploy goes on, before GitHub holds it as live or its container is read again.
        going = deployment(HEAD, PREVIOUS, outcome="", state="in_progress")
        store("github.repository", repository(deployments=[going, deployment("e" * 40)]))
        store(REHEARSAL_KIND, {"revision": BUILT, "image": going["image"], "result": REHEARSAL_PASSED})
        with mock.patch("hq.platform.application.request.path.own_container_id", return_value="f" * 12):
            found = hq_context(principal=cli_principal())

            self.assertEqual({item.standing.update_state for item in containers()}, {UP_TO_DATE})
            self.assertEqual((found.release.behind, found.release.commit), (False, HEAD))


@SITE
class ProblemTests(TestCase):
    def test_a_finding_about_its_controller_is_its_own(self):
        estate()
        store(
            RENDER_STATUS_KIND,
            {"renderer": "hq", "state": "read", "status": {"last_attempt": {"at": stamp(), "outcome": "current"}}},
        )
        first, second = own("192.0.2.44")
        with first, second:
            found = hq_context(principal=cli_principal())

        self.assertEqual(found.status[0], "serious")
        # A controller is what HQ sees through, so its problems are drawn there.
        self.assertEqual(set(found.parts), {"sight"})
        self.assertIn("serious", {tile.value.tone for tile in found.tiles})

    def test_hqs_row_on_services_counts_a_problem_only_a_wider_read_is_told(self):
        with as_production(), seeds.built("deploy-unsigned") as owner, projection_scope():
            narrow = Principal("example", WEB_INTERFACE, frozenset({Capability.READ}))
            told, untold = (hq_context(principal=reader).status for reader in (web_principal(owner), narrow))
            health = listed_service(example_estate.names.HQ).health

        self.assertEqual((told[0], untold[0]), ("serious", "good"))
        self.assertEqual((health.tone, health.label), told)

    def test_hqs_page_and_its_row_on_services_count_what_a_cause_elsewhere_did_to_hq(self):
        cause = {"deploy-failed": "deploy-running", "worker-image-missing": "unit-not-installed"}
        with as_production():
            for seed, owner in seeds.each_built(cause):
                with self.subTest(seed=seed), projection_scope():
                    page = hq_context(principal=web_principal(owner))
                    health = listed_service(example_estate.names.HQ).health
                    self.assertEqual([item["rule"] for item in page.problems], [cause[seed]])
                    self.assertEqual((health.tone, health.label), page.status)


@SITE
class PageTests(TestCase):
    def setUp(self):
        operator(self.client)
        first, second = own("192.0.2.44")
        first.start()
        second.start()
        self.addCleanup(first.stop)
        self.addCleanup(second.stop)

    def test_unreadable_units_render_as_a_sentence(self):
        estate()
        store(UNIT_KIND, reachable=False, error="")

        response = self.client.get(reverse("hq_self"))

        self.assertContains(response, "could not read")

    def test_the_controllers_row_says_its_last_run_that_ended(self):
        from ..hq_context.work_part import work
        from ..unit_flow import RUN, UnitWay, _rows

        started, ended, triggered = timedelta(seconds=12), timedelta(seconds=40), timedelta(hours=2)
        store(
            UNIT_KIND,
            {
                "unit": "severino-hq-controller.timer", "load": "loaded", "active": "active", "sub": "waiting",
                "last_trigger_at": stamp(triggered), "next_elapse_at": stamp(timedelta(minutes=-15)),
                "activates": "severino-hq-controller.service", "read_at": stamp(),
            },
            # Under way again: its own pass took the reading.
            {
                "unit": "severino-hq-controller.service", "load": "loaded", "active": "activating", "sub": "start",
                "result": "success", "started_at": stamp(started), "ended_at": stamp(ended), "read_at": stamp(),
            },
        )  # fmt: skip

        # Only a run of it that went wrong is told, so one from before its last run to end is an earlier one's.
        for failed, tone, state in (
            (None, "good", "done"),
            (2 * ended, "good", "done"),
            (timedelta(0), "serious", "failed"),
        ):
            with self.subTest(failed=failed):
                if failed is not None:
                    InboundEvent.objects.create(
                        provider="host",
                        event="own_run.failed",
                        subject="severino-hq-controller.service",
                        delivery_id=str(failed),
                        source=InboundSource.HOST,
                        outcome=InboundOutcome.APPLIED,
                        received_at=timezone.now() - failed,
                    )
                (timer,) = work().jobs
                self.assertEqual(timer.tone, tone)
                units = _rows()
                way = UnitWay(units["severino-hq-controller.timer"], units["severino-hq-controller.service"])
                self.assertEqual(RUN.of(way).standing.state, state)
                self.assertEqual(timer.last_run.isoformat(), stamp(ended).replace("Z", "+00:00"))

    def test_only_a_start_systemd_checked_reads_as_skipped(self):
        from ..hq_context.work_part import work

        # As systemd answers for a unit it has not started since the machine did.
        unit = {"load": "loaded", "active": "inactive", "sub": "dead", "result": "success", "condition": "no"}
        store(
            UNIT_KIND,
            {**unit, "unit": "example-a.service", "read_at": stamp()},
            {**unit, "unit": "example-b.service", "condition_at": stamp(), "read_at": stamp()},
        )

        self.assertEqual([each.result for each in work().jobs], ["Not run since restart", "Skipped"])

    def test_the_machine_page_says_hq_is_up_to_date(self):
        estate()

        response = self.client.get(reverse("control_plane:machine", args=["example-box"]))

        self.assertContains(response, "Up to date")


@SITE
class ResourceTests(TestCase):
    def test_an_agent_asks_hq_how_it_is(self):
        from ..resources import list_resource

        estate()
        first, second = own("192.0.2.44")
        with first, second:
            found = list_resource("hq", {}, principal=cli_principal())

        self.assertEqual((found["count"], found["status"]), (0, "good"))
        self.assertFalse(found["release"]["behind"])
        self.assertEqual(found["where"]["container"], "example-box:app")

    def test_every_answer_names_the_release_production_runs_after_a_deploy_that_failed(self):
        from ..resources import get_resource, list_resource
        from ..security import cli_principal

        older = "e" * 40
        # The newest deploy, of the head, failed and put back the image that ran before it.
        failed = deployment(HEAD, PREVIOUS, outcome="not-deployed", state="failure")
        ran = {**deployment(older), "created_at": stamp(timedelta(hours=1))}
        estate(deployments=[{**failed, "created_at": stamp()}, ran])
        first, second = own("192.0.2.44")
        with first, second:
            release = list_resource("hq", {}, principal=cli_principal())["release"]
            container = get_resource("containers", "example-box:app", principal=cli_principal())
            listed = list_resource("releases", {}, principal=cli_principal())["items"]

        (live,) = (each["commit"] for each in listed if each["live_from"] and not each["live_until"])
        self.assertEqual((release["revision"], live, container["repository"]["deployed"]), (older,) * 3)
        # It runs the release production runs, so only the branch ahead of it is said.
        self.assertEqual((release["behind"], release["runs_deployed"]), (True, True))

    def test_what_each_event_of_a_deploy_tells_is_what_the_next_read_says(self):
        """A release's run started, its deploy waited for its reviewer, was
        approved and went live, then its run ended. An
        open update's checks ran, failed, ran again and ran on a newer head,
        and main moved past a commit whose nightly run fails it. What every
        answer says after each event is what it says once GitHub is read again."""

        from .. import deploy_outcomes, releases
        from ..app_update_approval import _unapprovable
        from ..app_updates import of_pull
        from ..derivation_testing import uncached
        from ..findings.derived import estate_findings
        from ..github_estate import repositories
        from ..projection import projection_scope
        from ..resources import get_resource, list_resource

        principal = cli_principal()
        standings, live = deploy_outcomes.standings(), deploy_outcomes.declared()
        waits, began = standings[deploy_outcomes.AWAITING], standings[deploy_outcomes.DEPLOYING]
        minutes = [timedelta(minutes=each) for each in range(60)]
        # As the controller reports each, read once Deploy recorded the release and before it said how it stands.
        recorded = {
            **deployment(HEAD, outcome="", state=""), "created_at": stamp(minutes[40]), "subject": "Show each release",
        }  # fmt: skip
        run = {
            "connection_ref": "github", "repository": HQ, "branch": "main", "name": "Deploy", "id": 8,
            "event": "push", "sha": HEAD, "url": f"{RUN}/8", "created_at": stamp(minutes[41]),
        }  # fmt: skip

        # Main fails by the nightly run of an older commit until one passes.
        nightly = {
            "connection_ref": "github", "repository": HQ, "branch": "main", "name": "Nightly", "id": 7,
            "event": "schedule", "sha": "e" * 40, "status": "completed", "conclusion": "failure", "url": f"{RUN}/7",
            "jobs": [{"name": "audit", "status": "completed", "conclusion": "failure"}],
        }  # fmt: skip
        pull = {
            "connection_ref": "github", "repository": HQ, "number": 12, "head": "1" * 40, "author": "example-hq[bot]",
            "branch": "renovate/app", "base_branch": "main", "head_repository": HQ, "changed_files": 1,
            "files": [{"path": "compose/app/compose.yaml", "app": "app"}],
            "apps": [{"app": "app", "read": True, "images": []}],
        }  # fmt: skip
        # Main's head, its checks, and the update's, as the next read holds them.
        main, checks = {"sha": HEAD}, []

        def read(at: timedelta, release: dict, *runs: dict, head: dict, checks: list, pull: dict) -> None:
            older = deployment("e" * 40, PREVIOUS)
            # The run GitHub holds for the release, as the controller lists it.
            held = {key: run[key] for key in ("id", "name", "sha", "url", "created_at")}
            waiting = [{**held, "environments": ["production"]}] if release["state"] == waits["state"] else []
            fields = {"head": head, "check_runs": checks, "updater": "example-hq[bot]", "read_at": stamp(at)}
            store("github.repository", repository(deployments=[release, older], waiting=waiting, **fields))
            store("github.workflow_run", nightly, *runs)
            store("github.open_pull_request", pull)

        def answers() -> dict:
            first, second = own("192.0.2.44")
            with first, second, uncached(), projection_scope():
                (update,) = of_pull(f"{HQ}#12")
                return {
                    "main": (repositories()[HQ].checks.state, repositories()[HQ].checks.failing),
                    "pull": get_resource("pull_requests", "Example.HQ.12", principal=principal),
                    "update": update.checks_said,
                    "approval": _unapprovable(update),
                    "page": get_resource("releases", HEAD, principal=principal),
                    "findings": {
                        (each.rule, each.subject, str(each.claim), str(each.evidence))
                        for each in estate_findings(principal=principal)
                    },
                    "hq": list_resource("hq", {}, principal=principal)["release"],
                    "container": get_resource("containers", "example-box:app", principal=principal)["repository"],
                    "run": releases.live_run(),
                    "runs": repositories()[HQ].runs,
                    "waiting": repositories()[HQ].waiting,
                }

        estate()
        found, release = [], recorded
        first = {"head": {"sha": HEAD}, "checks": [], "pull": {**pull, "check_runs": check_runs(scan="")}}
        for state, status, at in (
            (None, "in_progress", minutes[35]),
            (waits, "", minutes[33]),
            (began, "", minutes[30]),
            (live["live"], "", minutes[20]),
            (None, "completed", minutes[10]),
        ):
            with self.subTest(status or state["description"]):
                if state is None:
                    conclusion = "failure" if status == "completed" else ""
                    tell_run(status, conclusion or None, said=at, made=minutes[41])
                    run |= {"status": status, "conclusion": conclusion, "updated_at": stamp(at)}
                else:
                    said = {"state": state["state"], "description": state["description"]}
                    tell(HEAD, said=at, made=minutes[40], **said)
                    ended = {} if state in (waits, began) else {"outcome": "live", "ended_at": stamp(at)}
                    release = {**release, **said, "url": f"{RUN}/8/job/8", "state_at": stamp(at), **ended}
                # Every event so far laid over the one read before them all.
                read(minutes[39], recorded, **first)
                found.append(told := answers())
                read(at - minutes[1], release, run, **first)
                self.assertEqual(told, answers())
                self.assertIsNot(told["hq"]["runs_deployed"], False, "a deploy of what runs is never undeployed")
                # Of the release that runs, which every deploy that went live found signed, never of the one under way.
                signature = (told["hq"]["verification"], told["container"]["verified"])
                self.assertEqual(signature, ("Signature verified", True))

        def moved(at: timedelta) -> dict:
            """What every answer says of the events told by now, which is what the next read says."""

            read(minutes[39], recorded, **first)
            told = answers()
            now = {"head": main, "checks": checks, "pull": pull}
            read(at - timedelta(seconds=30), release, run, **now)
            self.assertEqual(told, answers())
            return told

        sha, newer, landed = pull["head"], "2" * 40, "3" * 40
        pull["check_runs"] = [job("scan", "success", sha=sha, run=9, said=minutes[9])]
        passed = moved(minutes[9])
        self.assertEqual((passed["pull"]["checks"], passed["approval"]), ("Checks passed", None))

        pull["check_runs"] = [job("scan", "failure", sha=sha, run=9, said=minutes[8])]
        tell_suite("GitHub Actions", "failure", sha=sha, said=minutes[8])
        failed = moved(minutes[8])
        self.assertEqual((failed["pull"]["failing"], failed["update"].failing), ("scan", "scan"))

        pull["check_runs"] = [job("scan", "success", sha=sha, run=9, said=minutes[7])]
        self.assertEqual(moved(minutes[7])["update"].badge, "Checks passed", "a failed job that passes again passed")

        # An app that sends no event of each check says its suite failed.
        suite = {"name": "Example Scan", "status": "completed", "conclusion": "failure"}
        tell_suite("Example Scan", "failure", sha=sha, said=minutes[6])
        pull["check_runs"] = [*pull["check_runs"], {**suite, "completed_at": stamp(minutes[6])}]
        self.assertEqual(moved(minutes[6])["pull"]["failing"], "Example Scan")

        pull |= {"head": newer, "check_runs": []}
        by = {"user": {"login": pull["author"]}, "base": {"sha": HEAD, "ref": "main"}, "draft": False, "state": "open"}
        ends = {
            "head": {"sha": newer, "ref": pull["branch"], "repo": {"full_name": HQ}},
            "updated_at": stamp(minutes[5]),
        }
        arrive("pull_request.synchronize", {"action": "synchronize", "pull_request": {"number": 12, **by, **ends}})
        pull["check_runs"] = [job("scan", "", sha=newer, run=10, said=minutes[4])]
        running = moved(minutes[4])
        self.assertEqual([each["status"] for each in running["pull"]["jobs"]], ["in_progress"])
        self.assertIn("Its checks are running", str(running["approval"].held))

        main = {"sha": landed, "url": "u", "message": "Say it", "author": "example", "date": stamp(minutes[3])}
        commit = {"url": "u", "message": "Say it", "author": {"username": "example"}, "timestamp": main["date"]}
        at = int((timezone.now() - minutes[3]).timestamp())
        arrive(
            "push", {"ref": "refs/heads/main", "after": landed, "head_commit": commit, "repository": {"pushed_at": at}}
        )
        checks = [job("lint", "", sha=landed, run=11, said=minutes[2])]
        pushed = moved(minutes[2])
        self.assertEqual(pushed["main"], ("failure", ["Deploy", "audit"]), "a push clears no run that failed")
        self.assertIn("github-failing", {rule for rule, *_ in pushed["findings"]})

        _, held, approved, went, over = found
        self.assertEqual([[run["sha"] for run in each["waiting"]] for each in (held, approved)], [[HEAD], []])
        self.assertTrue(went["page"]["live_from"] and not went["page"]["live_until"])
        self.assertEqual(
            [(each["run"].id, each["run"].status) for each in (went, over)], [(8, "in_progress"), (8, "completed")]
        )

    def test_a_commit_deployed_again_after_another_is_what_production_runs_whatever_order_its_events_came_in(self):
        from ..github_estate import repositories

        between = "f" * 40
        estate(deployments=[deployment("e" * 40, PREVIOUS)])
        # Three deploys told before any read lands, each success followed by GitHub marking the one before inactive.
        tell(HEAD, "in_progress", job=1, said=timedelta(minutes=60))
        tell(HEAD, job=1, said=timedelta(minutes=55))
        tell(between, "in_progress", job=2, said=timedelta(minutes=50), digest=PREVIOUS)
        tell(between, job=2, said=timedelta(minutes=45), digest=PREVIOUS)
        tell(HEAD, "inactive", job=1, said=timedelta(minutes=44))
        tell(HEAD, "in_progress", job=3, said=timedelta(minutes=40))
        tell(HEAD, job=3, said=timedelta(minutes=35))
        tell(between, "inactive", job=2, said=timedelta(minutes=34), digest=PREVIOUS)

        self.assertEqual(repositories()[HQ].deployed_sha, HEAD)

    def test_a_status_the_read_already_holds_or_with_nothing_to_mark_adds_no_deploy(self):
        from ..github_estate import repositories

        older = "e" * 40
        log = f"{RUN}/8/job/8"
        # Read after the head's deploy ended, its success arriving after the read began.
        estate(deployments=[{**deployment(HEAD), "url": log}, deployment(older, PREVIOUS)])

        def listed():
            return [item.sha for item in repositories()[HQ].releases]

        tell(HEAD)
        self.assertEqual(listed(), [HEAD, older], "a status of the deploy the read holds counts it once")
        # GitHub marks a deployment the read no longer keeps inactive.
        tell("d" * 40, "inactive", job=5, digest=PREVIOUS)
        self.assertEqual(listed(), [HEAD, older], "a mark with nothing to mark is no deploy")
        tell(HEAD, "in_progress", job=9)
        self.assertEqual(listed(), [HEAD, HEAD, older], "the same commit deployed again is a deploy of its own")
