"""What HQ makes of an image's own packages, where it was built and what is
vulnerable in it, and what it says of the release that would replace it."""

import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.observations.public_registry import (
    DIGEST_KIND as DIGEST,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_due import ReadingDue
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare

from .. import public_registry, reading_due
from ..containers.running import LABEL, PROVENANCE, REGISTRY, VULNERABLE, containers
from ..derivation_testing import frozen
from ..public_registry import vulnerability_reader, wanted_images
from ..relationships import relationships_for
from ..report_testing import bridged
from ..security import cli_principal
from ..upgrades import MAJOR, PATCH, change_between, plans
from .network import Response, answering
from .test_containers import container, estate

TARGET = "sha256:" + "9" * 64


def published(app_tags=("v1.2.0", "v1.2.1"), digests=None):
    now = timezone.now().isoformat()
    store(
        "registry.image",
        *[
            {
                "image": "ghcr.io/example/app",
                "tags": list(app_tags),
                "digests": {"v1.2.1": TARGET} if digests is None else digests,
                "source": "https://github.com/example/app",
                "read_at": now,
            },
            {"image": "docker.io/example/web", "tags": ["1.0.0"], "read_at": now},
            {"image": "docker.io/example/kuma", "tags": ["1", "2"], "digests": {"2": TARGET}, "read_at": now},
        ],
    )


class PlanTests(TestCase):
    def test_a_move_is_sized_by_the_first_number_that_differs_and_hq_itself_is_never_planned_as_one(self):
        from .test_github_estate import store as github

        for before, after, size in (
            ("v1.2.0", "v1.2.1", PATCH),
            ("1.31.3-alpine", "1.32.0-alpine", "minor"),
            ("1", "2", MAJOR),
            ("latest", "2", "unknown"),
        ):
            self.assertEqual(change_between(before, after), size)

        github(repository="example/app", url="https://github.com/example/app")
        estate()
        published()
        plan = next(plan for plan in plans() if plan.container.running.name == "app")
        self.assertIn("own-pipeline", {blocker.id for blocker in plan.blockers})


APP = "ghcr.io/example/app@sha256:aaa"
APP_TARGET = f"ghcr.io/example/app@{TARGET}"
KUMA = "docker.io/example/kuma@sha256:bbb"
# The web container's image as its machine lists it, whose labels name no source.
WEB_IMAGE = {
    "connection_ref": "example-portainer",
    "host": "example-box",
    "id": "sha256:w",
    "tags": ["example/web:1.0.0"],
    "digests": ["example/web@sha256:web"],
    "containers": [{"container": "web", "reference": "example/web:1.0.0"}],
}
WEB = "docker.io/example/web@sha256:web"


def attested(key, *, packages=("pkg:npm/a@1",), source="", revision="abc1234", unread=""):
    record = {
        "digest": key,
        "image": key.partition("@")[0],
        "packages": list(packages),
        "sbom": "SPDX" if packages else "",
    }
    if source or revision:
        record["provenance"] = {
            "format": "SLSA 1.0",
            "source": source,
            "revision": revision,
            "builder": "",
            "finished_at": "2026-09-20T00:00:00+00:00",
            "materials": [
                "pkg:docker/docker/dockerfile@1",
                "pkg:docker/alpine@3.23",
                "pkg:docker/docker/buildkit-syft-scanner@stable-1",
            ],
        }
    if unread:
        record = {"digest": key, "unread": unread}
    return {**record, "read_at": timezone.now().isoformat()}


def found(id_, *, severity="high", fixed=("1.2.1",), package="a"):
    return {
        "id": id_,
        "package": package,
        "installed": "1",
        "fixed": list(fixed),
        "severity": severity,
        "summary": "",
        "url": f"https://osv.dev/vulnerability/{id_}",
        "modified": "m",
    }


def checked(key, findings):
    return {"digest": key, "checked": 1, "findings": list(findings), "read_at": timezone.now().isoformat()}


def item(name):
    return next(each for each in containers() if each.running.name == name)


class SourceTests(TestCase):
    def test_what_an_image_is_built_from_is_known_in_order_of_trust(self):
        def source():
            return item("app").standing.upstream, item("app").standing.source_from

        estate()
        # Its registry names it last, its label over that and its provenance.
        store("registry.image", {"image": "ghcr.io/example/app", "tags": ["v1.2.0"]})
        self.assertEqual(source(), ("example/app", REGISTRY))
        estate()
        store("registry.digest", attested(APP, source="https://github.com/example/fork"))
        self.assertEqual(source(), ("example/app", LABEL))

    def test_provenance_names_the_source_of_an_image_that_does_not(self):
        estate()
        store("portainer.image", WEB_IMAGE)
        store("registry.digest", attested(WEB, source="git@github.com:example/web.git"))

        found = item("web")
        self.assertEqual((found.standing.upstream, found.standing.source_from), ("example/web", PROVENANCE))
        self.assertEqual(found.commit_url, "https://github.com/example/web/commit/abc1234")
        self.assertEqual(found.standing.built_on, ("alpine:3.23",))


# What OSV answers for an image built from an untagged commit of its own
# module (a pseudo-version) with one vulnerable dependency, cut to what HQ
# reads. Each vulnerability is listed by OSV under its GHSA id and its GO id,
# the two naming each other as aliases.
MAIN = "pkg:golang/github.com/example/web@v0.0.0-20261118030823-d859bc092c89"
DEPENDENCY = "pkg:golang/github.com/example/dep/v2@v2.2.5"
RECORDED_MATCHES = {
    MAIN: ("GHSA-9mjw-79r6-c9m8", "GO-2024-3172"),
    DEPENDENCY: ("GHSA-p7v4-vr35-mj6f", "GO-2026-6791"),
}


def _detail(id_, aliases, module, *ranges, **rated):
    return {
        "id": id_,
        "aliases": aliases,
        "modified": "2026-10-19T21:41:22Z",
        "database_specific": rated,
        "affected": [
            {
                "package": {"name": f"github.com/example/{module}", "ecosystem": "Go"},
                "ranges": [{"type": "SEMVER", "events": [{name: version} for name, version in events]}],
            }
            for events in ranges
        ],
    }


_FROM_2_1 = (("introduced", "2.1.0"), ("fixed", "2.2.7"))
_FROM_2_3 = (("introduced", "2.3.0"), ("fixed", "2.3.4"))
RECORDED_DETAILS = {
    each["id"]: each
    for each in (
        _detail(
            "GHSA-9mjw-79r6-c9m8",
            ["CVE-2024-33662", "GO-2024-3172"],
            "web",
            (("introduced", "0"), ("fixed", "2.20.2")),
            severity="HIGH",
        ),
        _detail("GO-2024-3172", ["CVE-2024-33662", "GHSA-9mjw-79r6-c9m8"], "web", (("introduced", "0"),)),
        _detail(
            "GHSA-p7v4-vr35-mj6f", ["CVE-2026-95837", "GO-2026-6791"], "dep/v2", _FROM_2_1, _FROM_2_3, severity="HIGH"
        ),
        _detail("GO-2026-6791", ["CVE-2026-95837", "GHSA-p7v4-vr35-mj6f"], "dep/v2", _FROM_2_1 + _FROM_2_3),
    )
}


def osv_recorded(request):
    if request.method == "POST":
        queries = json.loads(request.content)["queries"]
        found = [RECORDED_MATCHES.get(query["package"]["purl"], ()) for query in queries]
        return Response({"results": [{"vulns": [{"id": id_, "modified": "m"} for id_ in ids]} for ids in found]})
    return Response(RECORDED_DETAILS[str(request.url).rpartition("/")[2]])


class VulnerabilityTests(TestCase):
    def test_an_image_of_its_own_untagged_commit_is_judged_by_what_a_release_can_fix(self):
        estate()
        store("portainer.image", WEB_IMAGE)
        store("registry.digest", {**attested(WEB, packages=(MAIN, DEPENDENCY), revision=""), "main": [MAIN]})
        with answering(osv_recorded):
            record = vulnerability_reader()(WEB)
        store("registry.vulnerabilities", *[{**record, "read_at": timezone.now().isoformat()}])

        standing = item("web").standing
        # Its own module is not matched against releases its commit is newer
        # than, and the dependency's one vulnerability is one finding.
        self.assertEqual([each.id for each in standing.findings], ["GHSA-p7v4-vr35-mj6f"])
        self.assertIn("GO-2026-6791", standing.findings[0].aliases)
        # The module its SBOM names is the source when the image names none.
        self.assertEqual((standing.upstream, standing.source_from), ("example/web", "sbom"))
        # No release fixes it, so it is said and never raised.
        self.assertEqual((standing.urgent, standing.state != VULNERABLE), ((), True))
        result = next(each for each in item("web").supply_chain.results if each.check.id == "no-urgent")
        self.assertTrue(result.met)
        self.assertIn(standing.unfixed_said, result.reading.evidence)

    def test_a_serious_vulnerability_is_urgent_once_the_newest_release_is_clear_of_it(self):
        estate()
        published()
        store("registry.digest", attested(APP), attested(APP_TARGET))

        def standing_with(target):
            store("registry.vulnerabilities", *[checked(APP, [found("HIGH")]), *target])
            return item("app").standing, next(
                each for each in item("app").supply_chain.results if each.check.id == "no-urgent"
            )

        standing, result = standing_with([checked(APP_TARGET, [])])
        self.assertEqual((standing.state, standing.summary), (VULNERABLE, "1 serious vulnerability"))
        self.assertEqual(result.state, "unmet")

        standing, result = standing_with([checked(APP_TARGET, [found("HIGH")])])
        self.assertNotEqual(standing.state, VULNERABLE)
        self.assertTrue(result.met)

        standing, result = standing_with([])
        self.assertNotEqual(standing.state, VULNERABLE)
        self.assertEqual(result.state, "unavailable")


class UpgradeTests(TestCase):
    def test_an_upgrade_is_vetted_by_what_the_targets_packages_clear_and_bring_and_its_publisher_attached(self):
        def plan(target):
            store("registry.digest", attested(APP), target)
            return next(plan for plan in plans() if plan.container.running.name == "app")

        estate()
        published()
        container("app")
        store(
            "registry.vulnerabilities",
            checked(APP, [found("CLEARED"), found("KEPT", severity="low"), found("MINOR", severity="low")]),
            checked(APP_TARGET, [found("KEPT", severity="low"), found("BROUGHT", severity="critical")]),
        )

        whole = plan(attested(APP_TARGET))
        # It fixes what the title counts, never a finding the title leaves out.
        self.assertEqual([each.id for each in whole.fixes], ["CLEARED"])
        self.assertEqual([each.id for each in whole.introduces], ["BROUGHT"])
        self.assertIn("target-affected", [blocker.id for blocker in whole.blockers])

        reasons = {blocker.id for blocker in plan(attested(APP_TARGET, packages=(), revision="")).not_automatic}
        self.assertLessEqual({"no-provenance", "no-package-list"}, reasons)
        self.assertNotIn("target-unread", reasons)


class CadenceTests(TestCase):
    def test_a_vulnerability_detail_is_read_once_until_osv_modifies_it_and_past_the_budget_next_run(self):
        estate()
        store("registry.digest", attested(APP))
        store("registry.vulnerabilities", checked(APP, [found("A")]))
        listed = {"pkg:npm/a@1": [("A", "m"), ("B", "m"), ("C", "m")]}
        with (
            mock.patch("hq.platform.application.osv.matches", return_value=(1, listed)),
            mock.patch("hq.platform.application.osv.detail", side_effect=lambda id_: {"id": id_}) as asked,
        ):
            record = vulnerability_reader(budget=1)(APP)

        self.assertEqual([call.args[0] for call in asked.call_args_list], ["B"])
        self.assertIn("A", [each["id"] for each in record["findings"]])
        self.assertEqual(record["unresolved"], ["C"])

    def test_a_reading_with_nothing_to_look_up_stays_current(self):
        kinds = {each for each in public_registry.SOURCES if each.startswith("registry.")}
        with frozen() as clock:
            reading_due.declare(dict.fromkeys(kinds, reading_due.Clock(timedelta(days=1))))
            for _ in range(2):
                public_registry.refresh(principal=cli_principal())
                clock.shift(timedelta(days=60))
            old = ProviderInventory.objects.filter(kind__in=kinds, observed_at__lt=timezone.now() - timedelta(days=61))
            self.assertFalse(old.values_list("kind", flat=True))

    def test_a_sweep_owes_a_read_only_of_what_hq_has_not_read_as_it_runs_now(self):
        images, digests = {}, []

        def owed(**ran) -> set[str]:
            """What of the registry's a sweep of the containers leaves due."""

            containers = list(ProviderInventory.objects.get(kind="portainer.container").records)
            for record in containers:
                record["image"] = ran.get(record["name"], record["image"])
            bridged("inventory", {"portainer.container": {"ok": True, "records": containers}})
            due = ReadingDue.objects.filter(kind__in=("registry.image", DIGEST), due_at__lte=timezone.now())
            return set(due.exclude(subject="").values_list("subject", flat=True))

        def read():
            with (
                mock.patch.object(
                    public_registry,
                    "read_image",
                    side_effect=lambda name, runs: images.setdefault(name, {"references": list(runs)}),
                ),
                mock.patch.object(
                    public_registry, "read_digest", side_effect=lambda key: digests.append(key) or {"packages": []}
                ),
                mock.patch.object(public_registry, "read_upstream", return_value={}),
                override_settings(SEVERINO_RDAP_ENDPOINT=""),
            ):
                public_registry.refresh(principal=cli_principal())

        estate()
        self.assertLessEqual(set(wanted_images()), owed())
        read()
        self.assertEqual(owed(), set())

        # An upgrade applied: the container now runs a tag the image was not read for.
        self.assertEqual(owed(app="ghcr.io/example/app:v1.1.0"), {"ghcr.io/example/app"})
        images.clear()
        with frozen() as clock:
            clock.shift(timedelta(days=2))
            read()
        # What a digest carries never changes, so none is read twice.
        self.assertEqual(set(images), set(wanted_images()))
        self.assertTrue(digests)
        self.assertEqual(len(digests), len(set(digests)))


class ContainerJoinTests(TestCase):
    def test_every_reading_that_names_a_container_joins_to_it(self):
        estate()
        declare("example-box", "machine", {"name": "example-box", "addresses": ["192.0.2.10"]})
        container("web")
        container("app")
        named = {"connection_ref": "example-portainer", "host": "example-box"}
        network = {"name": "shop_default", "driver": "bridge", "subnets": ["172.20.0.0/16"]}
        store("portainer.network", named | network | {"containers": ["web", "app"]})
        store("portainer.runtime", *[named | {"container": name} for name in ("web", "kuma")])

        found = relationships_for("resource:example-box-web", principal=cli_principal())
        runs = relationships_for("machine:example-box", principal=cli_principal()).group("Runs").items

        (joined,) = found.group("On network").items
        self.assertEqual((joined.entity.label, joined.entity.detail), ("shop_default", "bridge\xa0· 172.20.0.0/16"))
        self.assertEqual(found.labels("Shares a network with"), ("app",))
        # The declared container once, by its own page; one nothing declares, by its reading.
        self.assertCountEqual(
            [(item.entity.label, bool(item.entity.url)) for item in runs],
            [("web", True), ("app", True), ("kuma", False)],
        )
