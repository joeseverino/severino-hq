"""HQ as a subject: its page and its resource, from what HQ already holds."""

import uuid
from datetime import UTC, timedelta
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.observations.host import RENDER_STATUS_KIND, UNIT_KIND
from hq.platform.application.security import cli_principal
from hq.platform.core.testing import declare, operator

from ..app_updates import update_said
from ..containers.words import UP_TO_DATE, UPDATE_AVAILABLE
from ..hq_context import counts, hq_context
from ..inventory_testing import store

DIGEST = "sha256:" + "a" * 64
PREVIOUS = "sha256:" + "b" * 64
IMAGE = f"ghcr.io/example/hq/composition@{DIGEST}"
HEAD = "c" * 40
SITE = override_settings(
    SEVERINO_SITE_HOST="hq.example.com",
    ALLOWED_HOSTS=["hq.example.com", "testserver"],
    SEVERINO_HQ_SOURCE="https://github.com/example/hq",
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


def repository(name: str = "example/hq", **fields) -> dict:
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


def tell(
    sha: str, state: str = "success", *, job: int = 8, said: timedelta = timedelta(0), digest: str = DIGEST
) -> None:
    """GitHub's deployment_status event for production's deploy of ``sha``
    by the Deploy job ``job``, said ``said`` ago, as the Worker forwards it
    (docs.github.com, webhook events and payloads, deployment_status). A
    success says its deploy went live; any other state says nothing."""

    from hq.domains.control_plane.provider_adapters.github import INBOUND, PROVIDER

    from .. import cadence
    from ..report_testing import bridged

    log = f"https://github.com/example/hq/actions/runs/{job}/job/{job}"
    body = {
        "action": "created",
        "deployment_status": {
            "id": job * 10 + len(state), "state": state, "description": LIVE if state == "success" else "",
            "environment": "production", "target_url": log, "log_url": log,
            "created_at": stamp(said), "updated_at": stamp(said),
        },
        "deployment": {
            "id": job, "sha": sha, "ref": "main", "task": "deploy",
            "payload": {"image": f"ghcr.io/example/hq/composition@{digest}"}, "environment": "production",
            "created_at": stamp(said + timedelta(minutes=5)), "updated_at": stamp(said),
        },
        "repository": {"full_name": "example/hq"},
    }  # fmt: skip
    arrived = {
        "provider": PROVIDER, "event": "deployment_status.created", "subject": "example/hq",
        "delivery_id": str(uuid.uuid4()), "received_at": stamp(),
        **INBOUND[PROVIDER].facts["deployment_status"].read(body),
    }  # fmt: skip
    with mock.patch.object(cadence, "_ring", return_value=True), TestCase.captureOnCommitCallbacks(execute=True):
        bridged("events", {"source": "worker", "events": [arrived]})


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


class CountTests(SimpleTestCase):
    def test_each_count_of_problems_agrees_with_its_number(self):
        problems = [{"status": "serious"}, {"status": "attention"}, {"status": "attention"}]

        self.assertEqual([words for _, words in counts(problems)], ["1 urgent", "2 need attention"])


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

        self.assertEqual(response.context["items"]["app"].standing.update_state, UP_TO_DATE)


@SITE
class ResourceTests(TestCase):
    def test_an_agent_asks_hq_how_it_is(self):
        from hq.platform.mcp import services
        from hq.platform.mcp.identity import set_principal

        from ..resources import list_resource
        from ..security import cli_principal, mcp_principal

        estate()
        first, second = own("192.0.2.44")
        self.enterContext(set_principal(mcp_principal()))
        with first, second:
            direct = list_resource("hq", {}, principal=cli_principal())
            through_mcp = services.list_resource("hq")

        for found in (direct, through_mcp):
            self.assertEqual((found["count"], found["status"]), (0, "good"))
            self.assertFalse(found["release"]["behind"])
            self.assertEqual(found["where"]["container"], "example-box:app")

    def test_every_answer_names_the_release_production_runs_after_a_deploy_that_failed(self):
        from ..resources import get_resource, list_resource
        from ..security import cli_principal

        older = "e" * 40
        # The newest deploy, of the head, failed and put back the image that ran before it.
        estate(deployments=[deployment(HEAD, PREVIOUS, outcome="not-deployed", state="failure"), deployment(older)])
        first, second = own("192.0.2.44")
        with first, second:
            release = list_resource("hq", {}, principal=cli_principal())["release"]
            container = get_resource("containers", "example-box:app", principal=cli_principal())

        self.assertEqual((release["revision"], release["deployed"], container["repository"]["deployed"]), (older,) * 3)
        # It runs the release production runs, so only the branch ahead of it is said.
        self.assertEqual((release["behind"], release["runs_deployed"]), (True, True))
        self.assertIn("main", release["standing"])

    def test_a_deploy_whose_success_arrives_after_the_read_is_what_every_answer_says_runs(self):
        from hq.domains.control_plane.models import ReadRequest
        from hq.domains.control_plane.observations.github import REPOSITORY_KIND

        from ..resources import get_resource, list_resource
        from ..security import cli_principal

        older = "e" * 40
        # Read while the head's deploy was under way, after its container started.
        estate(deployments=[deployment(HEAD, outcome="", state="in_progress"), deployment(older, PREVIOUS)])
        store(
            "portainer.runtime",
            {"connection_ref": "example-portainer", "host": "example-box", "container": "app", "started_at": stamp(timedelta(minutes=2))},
        )  # fmt: skip

        def answers():
            first, second = own("192.0.2.44")
            with first, second:
                return list_resource("hq", {}, principal=cli_principal()), get_resource(
                    "containers", "example-box:app", principal=cli_principal()
                )

        hq, _ = answers()
        self.assertIsNot(
            hq["release"]["runs_deployed"], False, "a deploy of what runs, not yet ended, is never undeployed"
        )

        tell(HEAD)

        hq, container = answers()
        release = hq["release"]
        self.assertEqual((release["revision"], release["deployed"], container["repository"]["deployed"]), (HEAD,) * 3)
        self.assertEqual((release["behind"], release["runs_deployed"], hq["count"]), (False, True, 0))
        # And the read that holds what the deploy verified is asked at once.
        self.assertIn(REPOSITORY_KIND, ReadRequest.objects.values_list("kind", flat=True))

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

        self.assertEqual(repositories()["example/hq"].deployed_sha, HEAD)

    def test_a_status_the_read_already_holds_or_with_nothing_to_mark_adds_no_deploy(self):
        from ..github_estate import repositories

        older = "e" * 40
        log = "https://github.com/example/hq/actions/runs/8/job/8"
        # Read after the head's deploy ended, its success arriving after the read began.
        estate(deployments=[{**deployment(HEAD), "url": log}, deployment(older, PREVIOUS)])

        def listed():
            return [item.sha for item in repositories()["example/hq"].releases]

        tell(HEAD)
        self.assertEqual(listed(), [HEAD, older], "a status of the deploy the read holds counts it once")
        # GitHub marks a deployment the read no longer keeps inactive.
        tell("d" * 40, "inactive", job=5, digest=PREVIOUS)
        self.assertEqual(listed(), [HEAD, older], "a mark with nothing to mark is no deploy")
        tell(HEAD, "in_progress", job=9)
        self.assertEqual(listed(), [HEAD, HEAD, older], "the same commit deployed again is a deploy of its own")
