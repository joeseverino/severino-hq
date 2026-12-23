import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.observations.public_registry import (
    DIGEST_KIND as DIGEST,
    DigestRecord,
    VulnerabilityFinding,
)
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.inventory_testing import store
from hq.platform.core.testing import declare

from ..containers.running import DECLARED, LABEL, PROVENANCE, REGISTRY, VULNERABLE, containers
from ..freshness import RETRY_AFTER
from ..public_registry import _due, registry_due, vulnerability_reader, wanted_images
from ..relationships import relationships_for
from ..report_testing import bridged
from ..security import cli_principal
from ..upgrades import plans
from .network import Response, answering
from .test_containers import container, estate
from .test_upgrades import TARGET, published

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
        # Its registry names it last, its label over that and its provenance, and what HQ declares over all.
        store("registry.image", {"image": "ghcr.io/example/app", "tags": ["v1.2.0"]})
        self.assertEqual(source(), ("example/app", REGISTRY))
        estate()
        store("registry.digest", attested(APP, source="https://github.com/example/fork"))
        self.assertEqual(source(), ("example/app", LABEL))
        container("app", source="https://github.com/example/declared")
        self.assertEqual(source(), ("example/declared", DECLARED))

    def test_provenance_names_the_source_of_an_image_that_does_not(self):
        estate()
        store("portainer.image", WEB_IMAGE)
        store("registry.digest", attested(WEB, source="git@github.com:example/web.git"))

        found = item("web")
        self.assertEqual((found.standing.upstream, found.standing.source_from), ("example/web", PROVENANCE))
        self.assertEqual(found.commit_url, "https://github.com/example/web/commit/abc1234")
        self.assertEqual(found.standing.built_on, ("alpine:3.23",))


# OSV's answers for an image built from an untagged commit of its own
# module (a pseudo-version) with one vulnerable dependency, recorded from
# api.osv.dev with the module paths renamed: the querybatch answer for each
# package, and each record's detail. Each vulnerability is listed by OSV
# under its GHSA id and its GO id, the two naming each other as aliases.
MAIN = "pkg:golang/github.com/example/web@v0.0.0-20261118030823-d859bc092c89"
DEPENDENCY = "pkg:golang/github.com/example/dep/v2@v2.2.5"
RECORDED_MATCHES = {
    MAIN: [
        {"id": "GHSA-9mjw-79r6-c9m8", "modified": "2024-12-04T22:18:00Z"},
        {"id": "GO-2024-3172", "modified": "2024-10-09T20:59:24.410942Z"},
    ],
    DEPENDENCY: [
        {"id": "GHSA-p7v4-vr35-mj6f", "modified": "2026-10-19T21:41:22.608698004Z"},
        {"id": "GO-2026-6791", "modified": "2026-11-23T20:30:11.270670887Z"},
    ],
}
RECORDED_DETAILS = {
    "GHSA-9mjw-79r6-c9m8": {
        "id": "GHSA-9mjw-79r6-c9m8",
        "aliases": ["CVE-2024-33662", "GO-2024-3172"],
        "summary": "Improper use of an encryption algorithm in the AesEncrypt function",
        "modified": "2024-12-04T22:18:00Z",
        "database_specific": {"cwe_ids": ["CWE-326", "CWE-327"], "severity": "HIGH", "github_reviewed": True},
        "affected": [
            {
                "package": {"name": "github.com/example/web", "ecosystem": "Go"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "2.20.2"}]}],
            }
        ],
    },
    "GO-2024-3172": {
        "id": "GO-2024-3172",
        "aliases": ["CVE-2024-33662", "GHSA-9mjw-79r6-c9m8"],
        "summary": "Improper use of an encryption algorithm in the AesEncrypt function in github.com/example/web",
        "modified": "2024-10-09T20:59:24.410942Z",
        "database_specific": {"review_status": "UNREVIEWED", "url": "https://pkg.go.dev/vuln/GO-2024-3172"},
        "affected": [
            {
                "package": {"name": "github.com/example/web", "ecosystem": "Go"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}]}],
            }
        ],
    },
    "GHSA-p7v4-vr35-mj6f": {
        "id": "GHSA-p7v4-vr35-mj6f",
        "aliases": ["CVE-2026-95837", "GO-2026-6791"],
        "summary": "CRI plugin: Checkpoint restore bypasses destination security context",
        "modified": "2026-10-19T21:41:22.608698004Z",
        "database_specific": {"github_reviewed": True, "cwe_ids": ["CWE-269"], "severity": "HIGH"},
        "affected": [
            {
                "package": {"name": "github.com/example/dep/v2", "ecosystem": "Go"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "2.1.0"}, {"fixed": "2.2.7"}]}],
            },
            {
                "package": {"name": "github.com/example/dep/v2", "ecosystem": "Go"},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "2.3.0"}, {"fixed": "2.3.4"}]}],
            },
        ],
    },
    "GO-2026-6791": {
        "id": "GO-2026-6791",
        "aliases": ["CVE-2026-95837", "GHSA-p7v4-vr35-mj6f"],
        "summary": "Checkpoint restore bypasses destination security context in github.com/example/dep/v2",
        "modified": "2026-11-23T20:30:11.270670887Z",
        "database_specific": {"url": "https://pkg.go.dev/vuln/GO-2026-6791", "review_status": "REVIEWED"},
        "affected": [
            {
                "package": {"name": "github.com/example/dep/v2", "ecosystem": "Go"},
                "ranges": [
                    {
                        "type": "SEMVER",
                        "events": [
                            {"introduced": "2.1.0"},
                            {"fixed": "2.2.7"},
                            {"introduced": "2.3.0"},
                            {"fixed": "2.3.4"},
                        ],
                    }
                ],
            }
        ],
    },
}


def osv_recorded(request):
    if request.method == "POST":
        queries = json.loads(request.content)["queries"]
        return Response(
            {"results": [{"vulns": RECORDED_MATCHES.get(query["package"]["purl"], [])} for query in queries]}
        )
    return Response(RECORDED_DETAILS[str(request.url).rpartition("/")[2]])


class VulnerabilityTests(TestCase):
    def test_an_image_of_its_own_untagged_commit_is_judged_by_what_a_release_can_fix(self):
        estate()
        store("portainer.image", WEB_IMAGE)
        store("registry.digest", {**attested(WEB, packages=(MAIN, DEPENDENCY), revision=""), "main": [MAIN]})
        with answering(osv_recorded):
            record = vulnerability_reader({})(WEB)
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
    def test_a_digest_is_read_once_and_a_failure_is_retried_later(self):
        now = timezone.now()
        read = DigestRecord(digest="x", read_at=now - timedelta(days=400))
        failed = DigestRecord(digest="x", unread="down", read_at=now)

        self.assertFalse(_due(read, DIGEST, now, force=True))
        self.assertFalse(_due(failed, DIGEST, now, force=False))
        self.assertTrue(_due(failed, DIGEST, now + RETRY_AFTER + timedelta(seconds=1), force=False))
        self.assertTrue(_due(None, DIGEST, now, force=False))

    def test_a_vulnerability_detail_is_read_once_until_osv_modifies_it_and_past_the_budget_next_run(self):
        estate()
        store("registry.digest", attested(APP))
        held = {("A", "a", "1"): VulnerabilityFinding.model_validate(found("A"))}
        listed = {"pkg:npm/a@1": [("A", "m"), ("B", "m"), ("C", "m")]}
        with (
            mock.patch("hq.platform.application.osv.matches", return_value=(1, listed)),
            mock.patch("hq.platform.application.osv.detail", side_effect=lambda id_: {"id": id_}) as asked,
        ):
            record = vulnerability_reader(held, budget=1)(APP)

        self.assertEqual([call.args[0] for call in asked.call_args_list], ["B"])
        self.assertIn("A", [each["id"] for each in record["findings"]])
        self.assertEqual(record["unresolved"], ["C"])

    def test_a_sweep_starts_a_read_only_for_what_hq_has_not_read_as_it_runs_now(self):
        def starts() -> bool:
            containers = list(ProviderInventory.objects.get(kind="portainer.container").records)
            with (
                mock.patch("hq.platform.application.outbound_work.start_for_host") as start,
                self.captureOnCommitCallbacks(execute=True),
            ):
                bridged("inventory", {"portainer.container": {"ok": True, "records": containers}})
            self.assertIn(start.mock_calls, ([], [mock.call("registry.refresh")]))
            return start.called

        estate()
        self.assertTrue(starts())

        store("registry.digest", attested(APP), attested(KUMA))
        read_for = {name: list(references) for name, references in wanted_images().items()}
        images = ProviderInventory.objects.get(kind="registry.image")
        images.records = [{**record, "references": read_for.get(record["image"], [])} for record in images.records]
        images.save()
        self.assertFalse(starts())

        # An upgrade applied: the container now runs a tag the image was not read for.
        for record in images.records:
            if record["image"] == "ghcr.io/example/app":
                record["references"] = ["ghcr.io/example/app:v1.1.0"]
        images.save()
        self.assertTrue(registry_due())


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
        self.assertEqual(found.labels("Talks to"), ("app",))
        # The declared container once, by its own page; one nothing declares, by its reading.
        self.assertCountEqual(
            [(item.entity.label, bool(item.entity.url)) for item in runs],
            [("web", True), ("app", True), ("kuma", False)],
        )
