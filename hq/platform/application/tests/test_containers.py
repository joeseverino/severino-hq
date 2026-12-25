from dataclasses import replace
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.observations.portainer import ContainerRecord, RuntimeRecord
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import SignedInTestCase, connection, declare

from ..attention import INFRASTRUCTURE, raised
from ..containers.findings import ADVISORY, UPDATE
from ..containers.reads import serialize_container
from ..containers.running import BEHIND, CURRENT, UNKNOWN, VULNERABLE, containers
from ..containers.tally import Tally, tally
from ..derivation_testing import uncached
from ..entity_links import entity_link
from ..exposure import OPEN, Exposure, RouteExposure, front_door_names, listening_ports
from ..findings.derived import finding_key
from ..findings.model import Finding, Level, rule_of
from ..findings.steps import ByHand, Do, Why
from ..public_registry import wanted_digests, wanted_images
from ..security import cli_principal
from ..tone import Tone
from .test_github_estate import store as github


def exposed(level):
    """Every container reached at ``level``, through one synthetic name."""

    return mock.patch(
        "hq.platform.application.containers.findings.exposure_of_container",
        return_value=Exposure((RouteExposure("app.example.com", level, "", ""),)),
    )


def queued(rule=""):
    """The containers' findings as the queue carries them, each keyed by its rule."""

    with uncached():
        found = [item for item in raised(INFRASTRUCTURE) if rule_of(finding_key(item)) in {ADVISORY, UPDATE}]
    return tuple(item for item in found if not rule or rule_of(finding_key(item)) == rule)


def named(item, label):
    """The words of each of ``item``'s facts under ``label``, a linked record's included."""

    return [str(value) for each, value in item.evidence if each == label]


def running(name, image, host="example-box"):
    return {
        "name": name,
        "stack": name,
        "image": image,
        "state": "running",
        "status": "Up 2 days",
        "host": host,
        "host_address": "",
        "connection_ref": "example-portainer",
        "ports": [],
        "network_mode": "bridge",
        "portainer_managed": False,
    }


def container(name="web", **spec):
    return declare(
        f"example-box-{name}",
        "portainer.container",
        {"connection_ref": "example-portainer", "host": "example-box", "name": name, **spec},
    )


def estate(*, advisories=(), app_tags=("v1.2.0", "v1.3.0")):
    now = timezone.now().isoformat()
    store(
        "portainer.container",
        *[
            running("app", "ghcr.io/example/app:v1.2.0@sha256:aaa"),
            running("web", "example/web:1.0.0"),
            running("kuma", "example/kuma@sha256:bbb"),
        ],
    )
    store(
        "portainer.image",
        *[
            {
                "connection_ref": "example-portainer",
                "host": "example-box",
                "id": "sha256:bbb",
                "tags": ["example/kuma:1"],
                "created_at": "2025-10-20T17:53:48+00:00",
                "containers": [{"container": "kuma", "reference": "example/kuma@sha256:bbb"}],
            },
        ],
    )
    store(
        "registry.image",
        *[
            {
                "image": "ghcr.io/example/app",
                "tags": list(app_tags),
                "source": "https://github.com/example/app",
                "read_at": now,
            },
            {"image": "docker.io/example/web", "tags": ["1.0.0"], "read_at": now},
            {"image": "docker.io/example/kuma", "tags": ["1", "2"], "read_at": now},
        ],
    )
    store(
        "registry.upstream",
        *[
            {
                "repository": "example/app",
                "url": "https://github.com/example/app",
                "read_at": now,
                "releases": [
                    {"tag": "v1.3.0", "url": "https://github.com/example/app/releases/v1.3.0", "published_at": now}
                ],
                "advisories": list(advisories),
            },
        ],
    )


HIGH = {"id": "GHSA-high", "severity": "high", "summary": "s", "url": "u", "vulnerabilities": [["< 1.2.1", "1.2.1"]]}


class StandingTests(TestCase):
    def standings(self):
        return {item.running.name: item.standing for item in containers()}

    def test_each_container_is_judged_by_the_version_it_runs(self):
        estate(advisories=[HIGH, {**HIGH, "id": "GHSA-old", "vulnerabilities": [["< 1.0.0", "1.0.0"]]}])

        found = self.standings()

        app, web, kuma = found["app"], found["web"], found["kuma"]
        self.assertEqual((app.state, [item.id for item in app.advisories]), (VULNERABLE, ["GHSA-high"]))
        self.assertEqual((app.newer, app.release.url), (("v1.3.0",), "https://github.com/example/app/releases/v1.3.0"))
        self.assertEqual(web.state, CURRENT)
        # Digest-only: the tag it was pulled as comes from the machine's copy.
        self.assertEqual((kuma.tag, kuma.state, kuma.newer, kuma.source), ("1", BEHIND, ("2",), ""))
        self.assertEqual(containers()[0].running.name, "app")  # worst first

    def test_what_no_registry_answered_for_is_unknown_and_says_why(self):
        store(
            "portainer.container", running("web", "example/web:1.0.0"), running("orphan", "sha256:0123456789abcdef0123")
        )

        found = self.standings()

        self.assertEqual((found["web"].state, found["orphan"].state), (UNKNOWN, UNKNOWN))
        self.assertIn("by id only", found["orphan"].unread)

    def test_an_update_names_the_command_when_its_compose_project_was_read(self):
        estate()
        store(
            "portainer.runtime",
            *[
                {
                    "connection_ref": "example-portainer",
                    "host": "example-box",
                    "container": "kuma",
                    "service": "kuma-web",
                },
            ],
        )
        store(
            "portainer.compose_project",
            *[
                {
                    "connection_ref": "example-portainer",
                    "host": "example-box",
                    "name": "kuma",
                    "config_files": ["/opt/apps/kuma/compose.yaml", "/opt/apps/kuma/compose.override.yaml"],
                },
            ],
        )

        (item,) = [item for item in queued(UPDATE) if item.part == "kuma"]

        self.assertEqual(
            item.steps,
            (
                Do(
                    "On example-box, set the image of kuma in /opt/apps/kuma/compose.override.yaml.",
                    value="image: docker.io/example/kuma:2",
                    label="Set image",
                ),
                ByHand(
                    "Start container",
                    'ssh example-box "sudo docker compose -f /opt/apps/kuma/compose.yaml '
                    '-f /opt/apps/kuma/compose.override.yaml up -d kuma-web"',
                    Why.NO_COMMAND,
                    "example-box",
                ),
            ),
        )


def built(*, build=True, runs="example-thumb:local", **held):
    """thumb on example-box, started as ``runs``, from a tag no registry holds,
    of a service the apps repository's Compose file builds (or names only,
    ``build`` false), with the repository's ``held`` fields. Its machine's
    copy carries the repository digest Docker's containerd store gives a build."""

    reference = "example-thumb:local"
    store("portainer.container", *[running("thumb", runs)])
    copy = {"connection_ref": "example-portainer", "host": "example-box", "id": "sha256:ccc", "tags": [reference]}
    users = [{"container": "thumb", "reference": runs, "service": "thumb"}]
    digests = ["example-thumb@sha256:ccc"]
    store("portainer.image", *[{**copy, "digests": digests, "containers": users}])
    project = {"connection_ref": "example-portainer", "host": "example-box", "name": "thumb"}
    store("portainer.compose_project", *[{**project, "config_files": ["/srv/apps/thumb/compose.yaml"]}])
    service = {"path": "compose/thumb/compose.yaml", "service": "thumb", "image": reference, "build": build}
    github(compose=["compose/thumb/compose.yaml"], compose_images=[service], **held)


class BuiltHereTests(TestCase):
    """An image built on its host is classified once, where its standing is."""

    def thumb(self):
        (found,) = containers()
        return found

    def test_an_image_its_service_builds_is_judged_where_it_was_built_and_no_registry_is_asked(self):
        for case, arranged, asked in (
            ("built", {}, []),
            ("its name moved to a newer build", {"runs": "sha256:ccc"}, []),
            ("its service builds nothing", {"build": False}, ["docker.io/library/example-thumb"]),
        ):
            with self.subTest(case):
                built(**arranged)
                found = self.thumb()
                self.assertEqual((found.standing.built_here, list(wanted_images())), (not asked, asked))
                if not asked:
                    self.assertEqual((found.standing.state, found.standing.unread), (CURRENT, ""))
                    # Counted neither unknown nor run by tag, and never held to what only a registry's image can meet.
                    counted = tally([found])
                    self.assertEqual((counted.update_unknown, counted.pinned_said.tone), (0, "good"))
                    checked = {result.check.id for result in found.supply_chain.results}
                    self.assertFalse(checked & {"source-known", "tag-current"})
                    self.assertIn("no-urgent", checked)


class BaseTests(TestCase):
    """An image whose own package list is not to be had, checked by the image its labels say it was built on."""

    def test_the_base_stands_for_the_packages_only_where_the_image_lists_none_and_is_said_to(self):
        own, base = (f"ghcr.io/example/{name}@sha256:{pin * 64}" for name, pin in (("app", "a"), ("base", "b")))
        listing = {"digest": base, "packages": ["pkg:deb/debian/bash@5.2.37-2"], "sbom": "CycloneDX"}
        store("registry.vulnerabilities", {"digest": base, "checked": 1}, {"digest": own, "checked": 3})
        for case, named, attested, stands in (
            ("private", base, {"unread": "The registry keeps ghcr.io/example/app private"}, True),
            ("no list attached", base, {}, True),
            ("a list of its own", base, {"packages": ["pkg:npm/a@1", "pkg:npm/b@1", "pkg:npm/c@1"]}, False),
            ("no base named", "", {}, False),
        ):
            with self.subTest(case):
                store("portainer.container", {**running("app", own), "base": named})
                store("registry.digest", {"digest": own, **attested}, listing)
                (item,) = containers()
                self.assertEqual(base in wanted_digests(), stands)
                self.assertEqual(item.standing.packages, 1 if stands else len(attested.get("packages", ())))
                self.assertEqual("the image it is built on" in item.standing.checked_against, stands)
                self.assertEqual(serialize_container(item)["supply_chain"]["packages_of_base"], base if stands else "")


class ToneTests(TestCase):
    """Each fact's tone, decided where the fact is built."""

    def test_a_vulnerability_is_as_grave_as_its_severity_and_only_a_checked_package_list_is_good(self):
        checked = {"digest": "ghcr.io/example/app@sha256:aaa", "checked": 3, "findings": []}
        for case, advisories, tone in (
            ("high", [HIGH], "serious"),
            ("medium", [{**HIGH, "severity": "medium"}], "attention"),
            # Its project's advisories alone were read, which miss what its image adds.
            ("none known", [], ""),
            ("packages checked", [], "good"),
            # What matched is not rated, so nothing says it is not serious.
            ("severity unread", [], ""),
            ("severity unstated", [], ""),
        ):
            with self.subTest(case):
                estate(advisories=advisories)
                if case in ("packages checked", "severity unread", "severity unstated"):
                    unrated = {
                        "severity unread": {"unresolved": ["CVE-2026-0001"]},
                        "severity unstated": {"findings": [{"id": "CVE-2026-0001", "package": "a", "fixed": ["2"]}]},
                    }.get(case, {})
                    store("registry.vulnerabilities", {**checked, **unrated, "read_at": timezone.now().isoformat()})
                app = next(item.standing for item in containers() if item.running.name == "app")
                self.assertEqual(app.vulnerability_tone, tone)

    def test_what_nothing_fixes_asks_nothing_and_is_counted_only_behind_the_words(self):
        def known(severity, *fixed):
            return {"id": f"CVE-{severity}-{len(fixed)}", "package": "a", "severity": severity, "fixed": fixed}

        for findings, said in (
            ([known("critical"), known("high"), known("")], "none fixable"),
            ([known("low"), known("")], "none fixable"),
            ([known("low"), known("medium", "2")], "none serious"),
            ([known("critical"), known("high", "2")], "1 serious, no release yet"),
        ):
            with self.subTest(findings):
                estate(app_tags=("v1.2.0",))
                read = {"read_at": timezone.now().isoformat(), "checked": 3, "findings": findings}
                store("registry.vulnerabilities", {"digest": "ghcr.io/example/app@sha256:aaa", **read})
                app = next(item.standing for item in containers() if item.running.name == "app")
                self.assertEqual(app.vulnerabilities, said)
                self.assertFalse(queued(ADVISORY))

    def test_a_health_check_is_its_verdict_at_the_end_of_dockers_status(self):
        from ..containers.state import HealthCheck

        record = running("web", "example/web:1.0.0")
        said = {
            "Up 11 hours (healthy)": ("health check passing", "good"),
            "Up 2 minutes (unhealthy)": ("health check failing", "attention"),
            "Up 3 seconds (health: starting)": ("health check starting", "attention"),
        }

        for status, (words, tone) in said.items():
            with self.subTest(status):
                check = ContainerRecord.model_validate({**record, "status": status}).check
                self.assertIsInstance(check, HealthCheck)
                self.assertEqual((check.said, check.tone), (words, tone))
        self.assertIsNone(ContainerRecord.model_validate({**record, "status": "Up 11 hours"}).check)

    def test_a_tally_counts_the_containers_its_update_findings_name(self):
        # One a release fixes, and one whose next release brings its own.
        brought = {**HIGH, "id": "GHSA-brought", "vulnerabilities": [[">= 1.3.0", ""]]}
        for advisories in ([HIGH], [brought]):
            with self.subTest(advisories[0]["id"]):
                estate(advisories=advisories)
                with uncached(), exposed(OPEN):
                    named_by_updates = sum(len(named(item, "Container")) for item in queued(UPDATE))
                    self.assertEqual(tally(containers()).update_available, named_by_updates)

    def test_a_tally_leads_with_what_asks_something_of_a_reader(self):
        from ..containers.state import ContainerCount

        clean = Tally(
            count=ContainerCount(running=2, total=2),
            vulnerable=0,
            vulnerable_images=0,
            vulnerable_tone="good",
            unfixed=0,
            update_available=0,
            update_held=0,
            up_to_date=2,
            update_unknown=0,
            pinned=2,
            pulled=2,
            checkable=2,
        )

        self.assertEqual((clean.vulnerable_said.tone, clean.updates_said.tone, clean.pinned_said.tone), ("good",) * 3)
        self.assertEqual(clean.said.tone, "")
        stopped = replace(clean, count=ContainerCount(running=1, total=2)).said
        self.assertEqual((stopped.short, stopped.tone), ("1 of 2 running", "serious"))
        behind = replace(clean, update_available=1, up_to_date=1).said
        self.assertEqual((behind.short, behind.tone), ("1 has an update", "attention"))
        self.assertEqual(replace(clean, up_to_date=1).updates_said.tone, "")


class RefreshTests(TestCase):
    def test_the_upstreams_read_are_the_ones_the_images_name(self):
        from hq.platform.application.public_registry import refresh
        from hq.platform.application.security import cli_principal

        store("portainer.container", *[running("app", "example/app:1.0.0"), running("hub", "ghcr.io/example/hub:2")])
        read = {
            "docker.io/example/app": {
                "image": "docker.io/example/app",
                "tags": ["1.0.0"],
                "source": "https://github.com/example/app-src",
            },
            "ghcr.io/example/hub": {"image": "ghcr.io/example/hub", "tags": ["2"], "source": ""},
        }
        upstreams = []

        def upstream(repository):
            upstreams.append(repository)
            return {"repository": repository, "releases": [], "advisories": []}

        with (
            mock.patch(
                "hq.platform.application.public_registry.read_image", side_effect=lambda name, references: read[name]
            ),
            mock.patch("hq.platform.application.public_registry.read_upstream", side_effect=upstream),
            override_settings(SEVERINO_RDAP_ENDPOINT=""),
        ):
            refresh(principal=cli_principal(), force=True)

        self.assertEqual(sorted(upstreams), ["example/app-src", "example/hub"])
        stored = ProviderInventory.objects.get(kind="registry.image").records
        self.assertEqual(sorted(record["image"] for record in stored), sorted(read))


def _needs(response) -> dict[str, list[str]]:
    """Each image the page lists to act on, by why."""

    needs = response.context["view"].needs(containers())
    return {why: [group["standing"].label for group in groups] for why, groups in needs.items()}


class PageTests(SignedInTestCase):
    def test_the_page_leads_with_what_needs_you(self):
        estate(advisories=[HIGH])

        response = self.client.get(reverse("control_plane:containers"))

        listed = [label for held in _needs(response).values() for label in held]
        self.assertEqual(sorted(listed), ["example/kuma:1", "ghcr.io/example/app:v1.2.0"])
        self.assertContains(response, "GHSA-high")
        counted = tally(containers())
        self.assertEqual((counted.pinned, counted.checkable), (2, 1))

    def test_a_vulnerability_nothing_published_fixes_is_counted_apart_from_what_there_is_to_act_on(self):
        estate(advisories=[HIGH], app_tags=("v1.2.0",))

        with exposed(OPEN):
            counted = tally(containers())

        self.assertEqual((counted.vulnerable, counted.unfixed, counted.vulnerable_said.tone), (0, 1, "neutral"))

    def test_a_release_that_brings_an_advisory_of_its_own_is_no_update_yet(self):
        # v1.3.0 fixes it, and brings one of its own.
        estate(advisories=[HIGH, {**HIGH, "id": "GHSA-brought", "vulnerabilities": [[">= 1.3.0", ""]]}])

        with exposed(OPEN):
            found = _needs(self.client.get(reverse("control_plane:containers")))

        self.assertEqual(found, {"Update now": ["example/kuma:1"], "No update yet": ["ghcr.io/example/app:v1.2.0"]})

    def test_all_is_called_current_only_once_a_registry_answered_for_every_container(self):
        page = reverse("control_plane:containers")
        store("portainer.container", running("web", "example/web:1.0.0"))
        self.assertNotContains(self.client.get(page), "All up to date")

        estate(app_tags=("v1.2.0",))
        store("portainer.container", running("web", "example/web:1.0.0"))
        self.assertContains(self.client.get(page), "All up to date")

    def test_a_compose_file_copied_to_start_it_is_not_where_it_is_defined(self):
        from ..containers.running import _compose_files

        store(
            "portainer.compose_project",
            *[
                {
                    "host": "example-box",
                    "name": "app",
                    "connection_ref": "example-portainer",
                    "config_files": ["/run/app-compose.X1/next.yml", "/opt/apps/app/docker-compose.yml"],
                },
            ],
        )

        self.assertEqual(_compose_files()[("example-box", "app")], ("/opt/apps/app/docker-compose.yml",))

    def test_a_machine_draws_each_problem_where_its_rule_declares(self):
        from ..machine_context import problem_parts
        from ..plugins import gather_attention
        from ..problems import grouped, problems_by_part

        machine = entity_link("machine", "example-box")

        def about(rule: str, tone: Tone = Tone.ATTENTION, part: str = "") -> Finding:
            page = {"subject": "machine:example-box", "subject_link": machine, "part": part}
            step = Do("Example step.", label="Example step")
            return Finding(rule=rule, crossed=Level(tone), claim=f"Example {part or rule}", steps=(step,), **page)

        restart, key = about("reboot-pending"), about("tailnet-key-expiring")
        image = about("container-image-update", part="kuma")
        urgent = about("container-image-update", Tone.SERIOUS, part="db")
        found = (restart, key, image, urgent)
        entries = gather_attention((("hq.infrastructure", "Infrastructure", lambda: found, ()),))
        record = {"url": machine.url, "containers": [{"name": "kuma", "watcher": ""}], "presence": {}}
        with mock.patch("hq.platform.application.domains.domain_attention_items", return_value=entries):
            drawn = grouped(problems_by_part(problem_parts(record), cli_principal()))

        self.assertEqual(
            {part: {item["key"].partition(":")[2] for item in items} for part, items in drawn.items()},
            {
                "page": {finding_key(restart), finding_key(urgent)},
                "containers": {finding_key(image)},
                "tailnet": {finding_key(key)},
            },
        )

    def test_a_machine_draws_a_containers_update_under_its_containers(self):
        """Even where the update links the container's own page."""

        estate()
        container("kuma")

        with uncached():
            response = self.client.get(reverse("control_plane:machine", args=["example-box"]))

        drawn = {part: [item["key"] for item in items] for part, items in response.context["view"].by_part.items()}
        (update,) = [key for keys in drawn.values() for key in keys if key.endswith(":kuma") and "update" in key]
        self.assertIn(update, drawn["containers"])


class RetryTests(TestCase):
    def test_an_unresolved_digest_is_read_again_on_the_next_refresh(self):
        from hq.platform.application.public_registry import refresh
        from hq.platform.application.security import cli_principal

        store("portainer.container", *[running("app", "example/app:1.0.0")])
        answers = iter(
            [
                {
                    "image": "docker.io/example/app",
                    "tags": ["1.0.0", "1.0.1"],
                    "digests": {"1.0.1": ""},
                    "unresolved": ["1.0.1"],
                },
                {
                    "image": "docker.io/example/app",
                    "tags": ["1.0.0", "1.0.1"],
                    "digests": {"1.0.1": "sha256:" + "1" * 64},
                    "unresolved": [],
                },
            ]
        )
        with (
            mock.patch(
                "hq.platform.application.public_registry.read_image", side_effect=lambda name, references: next(answers)
            ),
            mock.patch("hq.platform.application.public_registry.read_upstream", side_effect=AssertionError),
            override_settings(SEVERINO_RDAP_ENDPOINT=""),
        ):
            refresh(principal=cli_principal(), force=True)
            refresh(principal=cli_principal(), force=True)

        (record,) = ProviderInventory.objects.get(kind="registry.image").records
        self.assertEqual((record["digests"]["1.0.1"], record["unresolved"]), ("sha256:" + "1" * 64, []))


class FrontDoorTests(TestCase):
    """A proxy is on no route, since routes pass through it; it is as exposed
    as the worst route that enters its machine."""

    def test_only_what_listens_at_the_front_door_of_the_machine_routes_enter_takes_them_in(self):
        entering = mock.patch(
            "hq.platform.application.exposure.routed_containers",
            return_value={("example-box", ""): frozenset({"app.example.com"})},
        )
        for case, machine, network, published, image, listens, takes in (
            ("publishes it", "example-box", "bridge", (80, 443), (), (80, 443), True),
            ("on the host network", "example-box", "host", (), (80, 81, 443), (80, 81, 443), True),
            ("publishes another port", "example-box", "bridge", (9000,), (), (9000,), False),
            ("listens on another port", "example-box", "host", (), (53,), (53,), False),
            ("on another machine", "other-box", "bridge", (443,), (), (443,), False),
        ):
            with self.subTest(case), entering:
                item = mock.Mock(running=mock.Mock(ports=published, network_mode=network), machine=mock.Mock())
                item.running.name, item.machine.name = "proxy", machine
                item.runtime = RuntimeRecord(connection_ref="", container="proxy", exposed_ports=image)
                self.assertEqual(listening_ports(item), listens)
                self.assertEqual(front_door_names(item), {"app.example.com"} if takes else frozenset())

    def test_a_port_docker_publishes_for_a_neighbor_is_not_the_host_networks(self):
        store(
            "portainer.container",
            {**running("proxy", "example/proxy:1"), "ports": [80, 443]},
            {**running("dns", "example/dns:1"), "network_mode": "host"},
        )
        store(
            "portainer.runtime",
            {
                "connection_ref": "example-portainer",
                "host": "example-box",
                "container": "dns",
                "network_mode": "host",
                "exposed_ports": [53, 80, 443],
            },
        )

        found = {item.running.name: listening_ports(item) for item in containers()}

        self.assertEqual(found, {"proxy": (80, 443), "dns": (53,)})


class VulnerabilityWordsTests(TestCase):
    def standing(self, **fields):
        from ..containers.running import ImageStanding
        from ..images import ImageRef

        return ImageStanding(image=ImageRef("ghcr.io/example/app", "v1.2.0"), tag="v1.2.0", pinned=False, **fields)

    def test_none_known_is_said_only_of_an_image_whose_advisories_or_packages_were_read(self):
        source = "https://github.com/example/app"
        refused = "the registry refused an anonymous read (HTTP 401); the image may be private."

        unread = self.standing(source=source, unread=refused)
        self.assertNotIn("none", unread.vulnerabilities)
        self.assertEqual(unread.vulnerabilities_note, refused)
        self.assertFalse(unread.checkable)

        read = self.standing(source=source, upstream_read_at=timezone.now())
        self.assertEqual(read.vulnerabilities, "none known")
        self.assertTrue(read.checkable)


class LeadActionTests(SignedInTestCase):
    def test_a_container_s_page_leads_with_restart_never_the_destructive_stop(self):
        from hq.platform.core.templatetags.action_tags import head_actions

        connection("portainer", "example-portainer", manages=True)
        store("portainer.container", running("web", "example/web:1.0.0"))
        response = self.client.get(reverse("control_plane:detail", args=[container().key]))

        lead = head_actions(response.context["page"].actions)[0][0]
        self.assertIn("/example-box-web/restart/", lead.url)
