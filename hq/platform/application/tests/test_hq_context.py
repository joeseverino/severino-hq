"""HQ as a subject: its page and its resource, from what HQ already holds."""

import uuid
from datetime import UTC, timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND, UNIT_KIND
from hq.platform.application.security import cli_principal
from hq.platform.core.testing import declare, operator

from ..app_updates import update_said
from ..containers.words import UPDATE_AVAILABLE
from ..hq_context import hq_context
from ..inventory_testing import store

DIGEST = "sha256:" + "a" * 64
PREVIOUS = "sha256:" + "b" * 64
# As its owner writes it, while a registry lower-cases the path of its image.
HQ = "Example/HQ"
IMAGE = f"ghcr.io/example/hq/composition@{DIGEST}"
HEAD = "c" * 40
SITE = override_settings(
    SEVERINO_SITE_HOST="hq.example.com",
    ALLOWED_HOSTS=["hq.example.com", "testserver"],
    SEVERINO_HQ_SOURCE=f"https://github.com/{HQ}",
    SEVERINO_HQ_REVISION=HEAD,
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
        "default_branch": "main", "head": {"sha": HEAD}, **fields,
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

    arrived = {
        "provider": PROVIDER, "event": event, "subject": HQ,
        "delivery_id": str(uuid.uuid4()), "received_at": stamp(),
        **INBOUND[PROVIDER].facts[event.partition(".")[0]].read({**body, "repository": {"full_name": HQ}}),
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


@SITE
class PageTests(TestCase):
    def setUp(self):
        operator(self.client)
        first, second = own("192.0.2.44")
        first.start()
        second.start()
        self.addCleanup(first.stop)
        self.addCleanup(second.stop)

    def test_the_page_derives_the_estates_findings_once(self):
        from ..derivation_testing import uncached
        from ..derivations import counting

        estate()

        # Nothing stored, as on a new process's first visit.
        with uncached(), counting() as (ran, _served):
            self.client.get(reverse("hq_self"))

        self.assertEqual(ran["estate.findings"], 1)

    def test_unreadable_units_render_as_a_sentence(self):
        estate()
        store(UNIT_KIND, reachable=False, error="")

        response = self.client.get(reverse("hq_self"))

        self.assertContains(response, "could not read")

    def test_a_timer_says_its_last_start_and_the_controllers_own_waits_for_its_next(self):
        from ..hq_context.work_part import work

        started, triggered, due = timedelta(seconds=12), timedelta(hours=2), timedelta(minutes=-15)
        store(
            UNIT_KIND,
            {
                "unit": "severino-hq-controller.timer", "load": "loaded", "active": "active", "sub": "waiting",
                "last_trigger_at": stamp(triggered), "next_elapse_at": stamp(due),
                "activates": "severino-hq-controller.service", "read_at": stamp(),
            },
            # Started since by its doorbell, and under way: this pass took the reading.
            {
                "unit": "severino-hq-controller.service", "load": "loaded", "active": "activating", "sub": "start",
                "started_at": stamp(started), "read_at": stamp(),
            },
        )  # fmt: skip

        (timer,) = work().jobs

        self.assertEqual(timer.result, "Waiting")
        self.assertEqual(timer.last_run.isoformat(), stamp(started).replace("Z", "+00:00"))
        self.assertIsNotNone(timer.next_run)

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
        approved and ended live with a check failed, then its run ended: what
        every answer says after each event is what it says once GitHub is
        read again."""

        from .. import deploy_outcomes, releases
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

        def read(at: timedelta, release: dict, *runs: dict) -> None:
            older = deployment("e" * 40, PREVIOUS)
            # The run GitHub holds for the release, as the controller lists it.
            held = {key: run[key] for key in ("id", "name", "sha", "url", "created_at")}
            waiting = [{**held, "environments": ["production"]}] if release["state"] == waits["state"] else []
            store("github.repository", repository(deployments=[release, older], waiting=waiting, read_at=stamp(at)))
            store("github.workflow_run", *runs)

        def answers() -> dict:
            first, second = own("192.0.2.44")
            with first, second, uncached(), projection_scope():
                return {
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
        for state, status, at in (
            (None, "in_progress", minutes[35]),
            (waits, "", minutes[33]),
            (began, "", minutes[30]),
            (live["live-check-failed"], "", minutes[20]),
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
                    ended = {} if state in (waits, began) else {"outcome": "live-check-failed", "ended_at": stamp(at)}
                    release = {**release, **said, "url": f"{RUN}/8/job/8", "state_at": stamp(at), **ended}
                # Every event so far laid over the one read before them all.
                read(minutes[39], recorded)
                found.append(told := answers())
                read(at - minutes[1], release, run)
                self.assertEqual(told, answers())
                self.assertIsNot(told["hq"]["runs_deployed"], False, "a deploy of what runs is never undeployed")
                # Of the release that runs, which every deploy that went live found signed, never of the one under way.
                signature = (told["hq"]["verification"], told["container"]["verified"])
                self.assertEqual(signature, ("Signature verified", True))

        _, held, approved, went, over = found
        self.assertEqual([[run["sha"] for run in each["waiting"]] for each in (held, approved)], [[HEAD], []])
        self.assertTrue(went["page"]["live_from"] and not went["page"]["live_until"])
        self.assertTrue(went["page"]["check_failed"])
        self.assertIn("release-check-failed", {rule for rule, *_ in went["findings"]})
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
