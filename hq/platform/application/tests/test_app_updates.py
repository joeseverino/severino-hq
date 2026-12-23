from django.test import TestCase

from hq.platform.application.inventory_testing import store

from ..app_updates import app_updates
from .test_container_standard import runtime
from .test_containers import HIGH, estate
from .test_github_estate import store as github
from .test_upgrades import TARGET, published

RUNNING = "ghcr.io/example/app:v1.2.0@sha256:aaa"
PINNED = f"ghcr.io/example/app:v1.2.1@{TARGET}"
# The login the reading says HQ's update run opens pull requests as.
UPDATER = "hq-example[bot]"
SERIOUS = {"id": "CVE-new", "package": "libexample", "severity": "critical", "fixed": ["2.0"], "url": "u"}


def moved(before=RUNNING, after=PINNED, service="app"):
    """One service's image as the reading says an update moves it."""

    return {"service": service, "before": before, "after": after}


def pull(number=7, app="app", moves=(), read=True):
    """Renovate's own pull request from the repository itself, changing ``app``'s Compose file alone."""

    file = {"path": f"compose/{app}/compose.yaml", "status": "modified", "additions": 1, "deletions": 1, "app": app}
    return {
        "number": number,
        "title": f"Update ghcr.io/example/app Docker tag to v1.2.1 ({number})",
        "url": f"https://github.com/example/alpha/pull/{number}",
        "author": UPDATER,
        "head": "f" * 40,
        "head_repository": "example/alpha",
        "branch": f"renovate/app-{number}",
        "base_branch": "main",
        "checks": {"state": "success", "total": 1, "failing": [], "running": 0},
        "files": [file],
        "changed_files": 1,
        "apps": [{"app": app, "read": read, "images": list(moves)}],
    }


def checked(digest, findings=()):
    return {"digest": f"ghcr.io/example/app@{digest}", "checked": 1, "findings": list(findings), "read_at": "x"}


def arranged(*pulls, scanned=(TARGET,), target_findings=(), advisories=(HIGH,)):
    """A container of example-box's app, its image's reading, and the open ``pulls``."""

    estate(advisories=list(advisories))
    published()
    store("portainer.runtime", *[runtime("app", service="app")])
    store(
        "portainer.compose_project",
        *[{"host": "example-box", "name": "app", "config_files": ["/srv/apps/app/compose.yaml"]}],
    )
    store(
        "registry.vulnerabilities",
        *[checked("sha256:aaa"), *(checked(digest, target_findings) for digest in scanned)],
    )
    github(compose=["compose/app/compose.yaml"], updater=UPDATER, pull_requests=list(pulls))


class AppUpdateTests(TestCase):
    def update(self):
        (found,) = app_updates()
        return found

    def test_the_cost_of_every_update_s_steps_does_not_grow_with_the_repositories_holding_one(self):
        from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND
        from hq.platform.core.tests.estate_sizes import assert_cost_does_not_grow

        from ..projection import MAX_PAGE_SIZE
        from ..security import cli_principal
        from ..sequence_reads import list_sequences
        from .test_containers import running

        def arrange(count):
            """``count`` apps of example-box, each moved by an open update in a repository of its own."""

            apps = [f"app-{index}" for index in range(count)]
            arranged()
            store("portainer.container", *[running(app, RUNNING) for app in apps])
            store("portainer.runtime", *[runtime(app, service="app") for app in apps])
            projects = [
                {"host": "example-box", "name": app, "config_files": [f"/srv/apps/{app}/compose.yaml"]} for app in apps
            ]
            store("portainer.compose_project", *projects)
            held = {
                "url": "https://github.com/example",
                "default_branch": "main",
                "head": {"sha": "abc"},
                "updater": UPDATER,
            }
            named = [({"connection_ref": "github", "repository": f"example/{app}"}, app) for app in apps]
            store(REPOSITORY_KIND, *[each | held | {"compose": [f"compose/{app}/compose.yaml"]} for each, app in named])
            pulls = [
                each | pull(app=app, moves=[moved()]) | {"head_repository": each["repository"]} for each, app in named
            ]
            store(PULL_REQUEST_KIND, *pulls)

        def updates(items):
            return sum(item["sequence"] == "app_update" for item in items)

        def draw(_count):
            return list_sequences(principal=cli_principal(), limit=MAX_PAGE_SIZE)["items"]

        assert_cost_does_not_grow(self, sizes=(1, 4), arrange=arrange, draw=draw, rows=updates)

    def test_a_serious_finding_the_new_pin_brings_is_named(self):
        arranged(pull(moves=[moved()]), target_findings=[SERIOUS])

        found = self.update()

        self.assertEqual([item.id for item in found.brings], ["CVE-new"])
        self.assertEqual(found.brings_said.tone, "serious")

    def test_an_update_its_image_scan_refused_says_what_it_brings_never_the_digest(self):
        from ..app_updates import update_state

        stated = f"{PINNED} adds fixable HIGH or CRITICAL findings its old pin lacked: CVE-2026-0001 in libexample"
        failure = {"step": "Scan", "annotations": [{"level": "failure", "message": stated}]}
        checks = {"state": "failure", "total": 1, "failing": ["Gates"], "running": 0, "failures": {"Gates": failure}}
        arranged(pull(moves=[moved()]) | {"checks": checks})

        state = update_state(self.update().containers[0])
        checked = next(step for step in state.flow.steps if step.title == "Checks")

        # Its version, how many and in what, never the digest the scan named.
        self.assertIn("v1.2.1 brings 1 fixable vulnerability", checked.standing.note)
        self.assertIn("libexample", checked.standing.note)
        self.assertNotIn("sha256", checked.detail)
        # What it brings reads from the same refusal, each id named.
        self.assertEqual(state.update.brings_said.short, "1 fixable vulnerability")
        self.assertIn("CVE-2026-0001 in libexample", state.update.brings_said.each)

    def test_what_an_image_s_update_fixes_is_judged_against_its_pin_never_a_release_of_another_line(self):
        from ..containers.running import VULNERABLE, containers

        arranged(pull(moves=[moved()]), advisories=())
        later = "sha256:" + "8" * 64
        published(app_tags=("v1.2.0", "v1.2.1", "v2.0.0"), digests={"v1.2.1": TARGET, "v2.0.0": later})

        def standing(clears):
            """The app's standing, its running image holding a critical
            finding that the release ``clears`` names alone is clear of."""

            held = [SERIOUS]
            store(
                "registry.vulnerabilities",
                *[
                    checked("sha256:aaa", held),
                    checked(TARGET, () if clears == "v1.2.1" else held),
                    checked(later, () if clears == "v2.0.0" else held),
                ],
            )
            return next(item.standing for item in containers() if item.running.name == "app")

        # Only the other line's release is clear of it: nothing the update moves to fixes it.
        other = standing("v2.0.0")
        self.assertNotEqual(other.state, VULNERABLE)
        self.assertEqual(other.urgent, ())
        self.assertNotIn("v2.0.0", other.vulnerabilities_note)
        self.assertEqual(self.update().fixes, ())

        # The pin is clear of it: the fix is named by the pin.
        pinned = standing("v1.2.1")
        self.assertEqual(pinned.state, VULNERABLE)
        self.assertIn("v1.2.1 fixes", pinned.vulnerabilities_note)
        self.assertEqual([item.id for item in self.update().fixes], ["CVE-new"])

    def test_the_plan_a_card_weighs_is_of_the_move_its_pull_request_offers(self):
        from django.urls import reverse

        from hq.platform.core.testing import declare, operator

        arranged(pull(moves=[moved()]))
        # A major release published since Renovate opened the patch.
        published(app_tags=("v1.2.0", "v1.2.1", "v2.0.0"))
        operator(self.client)
        spec = {"host": "example-box", "name": "app", "connection_ref": "example-portainer"}
        declare("example-box-app", "portainer.container", spec)

        container = self.client.get(reverse("control_plane:detail", args=["example-box-app"])).context["view"].container

        self.assertEqual((container.plan.target_tag, container.plan.change), ("v1.2.1", "patch"))
        self.assertEqual(container.state.move.said, "v1.2.0 to v1.2.1")

    def test_each_row_names_the_pin_its_pull_request_moves_to_and_a_later_release_of_its_line_beside(self):
        from django.urls import reverse

        from hq.platform.core.testing import operator

        arranged(pull(moves=[moved()]))
        # A later release of the pin's line, and a major one beyond it.
        published(app_tags=("v1.2.0", "v1.2.1", "v1.3.0", "v2.0.0"))
        operator(self.client)

        response = self.client.get(reverse("control_plane:containers"))

        tables = {each.heading: each.bodies[0] for each in response.context["sections"] if each.bodies}
        image, size = next(
            row.cells[:2] for row in tables["Update now"].rows if "ghcr.io/example/app" in row.cells[0].piece.words
        )
        self.assertEqual((image.piece.context["to"], size.text), ("v1.2.1", "Patch update"))
        self.assertEqual([line.text for line in image.lines], ["v1.3.0 available"])
        update = next(row.cells[3] for row in tables["All containers"].rows if row.cells[0].text == "app")
        self.assertEqual((update.status.words, [line.text for line in update.lines]), ("v1.2.1", ["v1.3.0 available"]))
