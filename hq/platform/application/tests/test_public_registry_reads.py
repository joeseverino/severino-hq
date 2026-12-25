"""What HQ reads for itself: the images its containers run, the releases and
advisories GitHub publishes for the repository an image is built from, and
what OSV says is vulnerable in it and what fixes it."""

import json
from datetime import UTC, datetime, timedelta
from unittest import mock

import httpx2
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from hq.domains.control_plane.dns_lookup import LookupNotFound
from hq.domains.control_plane.observations.public_registry import VulnerabilityFinding as Finding
from hq.platform.application.inventory_testing import store
from hq.platform.core.errors import UpstreamUnavailable

from ..derivation_testing import frozen
from ..images import affected
from ..osv import finding, grouped, matches, query_of
from ..public_registry import read_upstream, wanted_images
from .network import Response, answering


def container(name, image, host="example-box"):
    return {"name": name, "image": image, "state": "running", "host": host}


def pulled(tags, *users, host="example-box"):
    return {
        "host": host,
        "id": "sha256:" + "a" * 64,
        "tags": list(tags),
        "containers": [{"container": user} for user in users],
    }


class WantedImagesTests(TestCase):
    def test_each_image_running_is_wanted_by_the_references_it_runs_as(self):
        store(
            "portainer.container",
            *[
                container("web", "example/web:1.0.0"),
                container("worker", "example/web:1.1.0"),
                container("hub", "ghcr.io/example/hub:2"),
                container("broken", ""),
            ],
        )

        self.assertEqual(
            wanted_images(),
            {
                "docker.io/example/web": ("example/web:1.0.0", "example/web:1.1.0"),
                "ghcr.io/example/hub": ("ghcr.io/example/hub:2",),
            },
        )

    def test_an_image_pinned_by_digest_alone_is_also_wanted_by_the_tag_it_was_pulled_as(self):
        digest = "example/web@sha256:" + "b" * 64
        store("portainer.container", *[container("web", digest), container("other", digest, host="example-other")])
        store(
            "portainer.image",
            *[
                pulled(("example/web:1.0.0", "example/web:latest", "example/other:3"), "web"),
                pulled(("example/web:9.9.9",), "web", host="example-elsewhere"),
            ],
        )

        self.assertEqual(
            wanted_images(),
            {"docker.io/example/web": tuple(sorted((digest, "example/web:1.0.0", "example/web:latest")))},
        )


RELEASES = [
    {
        "tag_name": "v1.2.0",
        "html_url": "https://github.com/example/app/releases/tag/v1.2.0",
        "published_at": "2026-01-02T00:00:00Z",
        "prerelease": False,
        "draft": False,
    },
    {
        "tag_name": "v1.3.0-rc.1",
        "html_url": "https://github.com/example/app/releases/tag/v1.3.0-rc.1",
        "prerelease": True,
        "draft": False,
    },
    {"tag_name": "v1.3.0", "html_url": "", "prerelease": False, "draft": True},
    {"tag_name": "", "prerelease": False, "draft": False},
    {
        "tag_name": "v1.1.0",
        "html_url": "https://example.com/elsewhere",
        "published_at": "2025-12-01T00:00:00Z",
        "prerelease": False,
        "draft": False,
    },
]
ADVISORIES = [
    {
        "ghsa_id": "GHSA-aaaa-bbbb-cccc",
        "cve_id": "CVE-2026-0001",
        "severity": "high",
        "summary": "A flaw.",
        "html_url": "https://github.com/example/app/security/advisories/GHSA-aaaa-bbbb-cccc",
        "published_at": "2026-01-03T00:00:00Z",
        "vulnerabilities": [
            {
                "package": {"ecosystem": "go", "name": "example"},
                "vulnerable_version_range": "< 1.2.0",
                "patched_versions": "1.2.0",
            },
            "not an entry",
        ],
    },
    {"ghsa_id": "GHSA-dddd-eeee-ffff", "cve_id": None, "severity": "low", "summary": "", "vulnerabilities": None},
    "not an advisory",
]


def github(releases, advisories):
    """GitHub's API, answering each page with its body, or 404 for None."""

    def answer(request):
        body = releases if "/releases" in request.url.path else advisories
        return Response({"message": "Not Found"}, status=404) if body is None else Response(body)

    return answering(answer)


class ReadUpstreamTests(SimpleTestCase):
    def test_it_keeps_published_releases_and_every_advisory_with_its_ranges(self):
        with github(RELEASES, ADVISORIES):
            read = read_upstream("example/app")

        self.assertEqual(read["url"], "https://github.com/example/app")
        self.assertEqual([release["tag"] for release in read["releases"]], ["v1.2.0", "v1.1.0"])
        self.assertEqual(read["releases"][0]["url"], "https://github.com/example/app/releases/tag/v1.2.0")
        # A link only becomes an href when it is a GitHub page.
        self.assertEqual(read["releases"][1]["url"], "")
        first, second = read["advisories"]
        self.assertEqual((first["id"], first["severity"]), ("CVE-2026-0001", "high"))
        self.assertEqual(first["vulnerabilities"], [["< 1.2.0", "1.2.0"]])
        self.assertEqual((second["id"], second["vulnerabilities"], second["url"]), ("GHSA-dddd-eeee-ffff", [], ""))

    def test_one_page_is_a_reading_none_is_not_found_and_no_answer_is_unavailable(self):
        with github(None, ADVISORIES):
            read = read_upstream("example/app")
        self.assertEqual((read["releases"], len(read["advisories"])), ([], 2))
        with github(None, None), self.assertRaises(LookupNotFound):
            read_upstream("example/gone")

        def unreachable(request):
            raise httpx2.ConnectError("connection refused")

        with answering(unreachable), self.assertRaises(UpstreamUnavailable):
            read_upstream("example/app")

    def test_a_refusal_says_when_to_ask_again_where_the_service_did(self):
        with frozen(datetime(2026, 1, 15, 12, tzinfo=UTC)):
            for status, headers, again in (
                (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1768482000"}, 60),
                (429, {"Retry-After": "120"}, 2),
                (429, {"Retry-After": "9" * 40}, None),
                (500, {"X-RateLimit-Remaining": "7", "X-RateLimit-Reset": "1768482000"}, None),
            ):
                with (
                    self.subTest(headers),
                    answering(lambda _request, s=status, h=headers: Response({}, h, status=s)),
                    self.assertRaises(UpstreamUnavailable) as refused,
                ):
                    read_upstream("example/app")
                self.assertEqual(
                    refused.exception.retry_at, again and timezone.now() + timedelta(minutes=again), headers
                )


class MatchTests(SimpleTestCase):
    def test_a_package_is_asked_by_its_distributions_release_or_its_url_and_not_where_osv_cannot_match_it(self):
        docker = "pkg:golang/github.com/docker/docker@v28.5.1%2Bincompatible"
        for purl, query in {
            "pkg:apk/alpine/busybox@1.36.1-r0?os_name=alpine&os_version=3.19.4": {
                "package": {"ecosystem": "Alpine:v3.19", "name": "busybox"},
                "version": "1.36.1-r0",
            },
            # Built from another source package, at its own version, as Syft names it.
            "pkg:apk/alpine/libssl3@3.1.4-r5?upstream=openssl&distro=alpine-3.18.5": {
                "package": {"ecosystem": "Alpine:v3.18", "name": "openssl"},
                "version": "3.1.4-r5",
            },
            "pkg:deb/debian/bsdutils@1%3A2.38.1-5?distro=debian-12&upstream=util-linux%402.38.1-5": {
                "package": {"ecosystem": "Debian:12", "name": "util-linux"},
                "version": "2.38.1-5",
            },
            # Its epoch beside the version, as Trivy names it.
            "pkg:deb/debian/git@2.47.3-0%2Bdeb13u1?arch=amd64&distro=debian-13.8&epoch=1": {
                "package": {"ecosystem": "Debian:13", "name": "git"},
                "version": "1:2.47.3-0+deb13u1",
            },
            f"{docker}?type=module": {"package": {"purl": docker}},
            "pkg:rpm/redhat/openssl@3.0": None,
            # No release named.
            "pkg:apk/alpine/busybox@1.36.1-r0": None,
            "not a purl": None,
        }.items():
            with self.subTest(purl):
                self.assertEqual(query_of(purl), query)

    def test_packages_are_asked_a_batch_at_a_time_and_each_answer_is_read_back_to_its_package(self):
        asked = []

        def osv(request):
            queries = json.loads(request.content)["queries"]
            asked.append([query["package"]["purl"] for query in queries])
            # OSV's querybatch answers one result per query, in order: here nothing for the first.
            hit = {"vulns": [{"id": f"GHSA-{len(asked)}", "modified": "m"}]}
            return Response({"results": [{}, hit][: len(queries)]})

        purls = [f"pkg:npm/p{n}@1" for n in range(5)]
        with answering(osv), mock.patch("hq.platform.application.osv.BATCH", 2):
            checked, found = matches([*purls, "pkg:rpm/x/y@1"])

        self.assertEqual(asked, [purls[0:2], purls[2:4], purls[4:5]])
        self.assertEqual((checked, found), (5, {purls[1]: [("GHSA-1", "m")], purls[3]: [("GHSA-2", "m")]}))


class SeverityTests(SimpleTestCase):
    def test_a_distributions_word_leads_then_the_databases_then_the_worst_of_its_vectors(self):
        from ..osv import severity

        # FIRST's own examples: CVSS 3.1 scores Heartbleed 7.5, CVSS 4.0 a worst case 10.
        three = {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"}
        four = {"type": "CVSS_V4", "score": "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:H/SI:H/SA:H"}
        named = {"database_specific": {"severity": "MODERATE"}}
        for case, record, urgency, said in (
            ("Debian calls it unimportant", {"severity": [four]}, "unimportant", "unimportant"),
            ("Debian has not judged it", {"severity": [three]}, "not yet assigned", "high"),
            ("the database's word", {**named, "severity": [four]}, "", "moderate"),
            ("the worst vector", {"severity": [three, four]}, "", "critical"),
            ("a vector that is none", {"severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/x"}]}, "", ""),
            ("nobody rates it", {}, "not yet assigned", ""),
        ):
            with self.subTest(case):
                self.assertEqual(severity(record, [{"ecosystem_specific": {"urgency": urgency}}]), said)

    def test_a_debian_advisory_is_left_out_where_a_vulnerability_it_fixes_is_said(self):
        purl = "pkg:deb/debian/openssl@3.5.9-1~deb13u1?distro=debian-13.8"

        def read(*records):
            return [each.id for each in grouped(Finding.model_validate(finding(record, purl)) for record in records)]

        upload = {"id": "DSA-6682-1", "upstream": ["CVE-2026-1", "CVE-2026-2"]}
        one, two = ({"id": f"DEBIAN-CVE-2026-{n}", "upstream": [f"CVE-2026-{n}"]} for n in (1, 2))
        self.assertEqual(read(upload, one, two), [one["id"], two["id"]])
        self.assertEqual(read(upload), [upload["id"]])


class FindingTests(SimpleTestCase):
    def test_a_finding_names_what_fixes_it_for_that_package_alone(self):
        vulnerability = {
            "id": "GHSA-x",
            "summary": "bad",
            "aliases": ["CVE-1"],
            "database_specific": {"severity": "HIGH"},
            "affected": [
                {
                    "package": {"ecosystem": "Go", "name": "github.com/docker/cli"},
                    "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "29.2.0"}]}],
                },
                # Another module whose path ends the same way.
                {
                    "package": {"ecosystem": "Go", "name": "github.com/other/cli"},
                    "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": "9.9.9"}]}],
                },
            ],
        }

        found = finding(vulnerability, "pkg:golang/github.com/docker/cli@v28.5.1", "m")

        self.assertEqual(found["package"], "github.com/docker/cli")
        self.assertEqual((found["installed"], found["fixed"], found["severity"]), ("v28.5.1", ("29.2.0",), "high"))
        self.assertEqual(found["url"], "https://osv.dev/vulnerability/GHSA-x")

    def test_a_distribution_package_is_fixed_by_its_own_release_alone(self):
        # DEBIAN-CVE-2024-45490 as api.osv.dev answers it: one source
        # package fixed separately in each release, and another package.
        vulnerability = {
            "id": "DEBIAN-CVE-2024-45490",
            "upstream": ["CVE-2024-45490"],
            "modified": "2026-11-02T12:02:49.267001856Z",
            "details": "An issue was discovered in libexpat before 2.6.3.",
            "affected": [
                {
                    "package": {
                        "ecosystem": "Debian:12",
                        "name": "expat",
                        "purl": "pkg:deb/debian/expat?arch=source&distro=bookworm",
                    },
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.5.0-1+deb12u1"}]}],
                },
                {
                    "package": {
                        "ecosystem": "Debian:13",
                        "name": "expat",
                        "purl": "pkg:deb/debian/expat?arch=source&distro=trixie",
                    },
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.6.2-2"}]}],
                },
                {
                    "package": {
                        "ecosystem": "Debian:12",
                        "name": "libxmltok",
                        "purl": "pkg:deb/debian/libxmltok?arch=source&distro=bookworm",
                    },
                    "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}]}],
                },
            ],
        }

        found = finding(vulnerability, "pkg:deb/debian/libexpat1@2.5.0-1?distro=debian-12&upstream=expat%402.5.0-1")

        self.assertEqual((found["package"], found["fixed"]), ("libexpat1", ("2.5.0-1+deb12u1",)))
        # Rated by nobody, so its severity is left out, never guessed.
        self.assertEqual(found["severity"], "")

    def test_a_publishers_range_is_read_as_written_and_what_cannot_be_read_is_unknown_never_safe(self):
        for version, ranges, hit in (
            ("7.10.0", [(">= 7.5.0 && < 7.15.2", "")], True),
            ("v2.5.0", [("v2.0.0 - v.2.4.0", "")], False),
            ("7.0.1", [("7.0.0, 7.0.1", "")], True),
            ("5.0", [("3.0.0 < 6.1.1", "")], True),
            ("7.15.4", [("All", "")], None),
            ("latest", [("< 1.0", "")], None),
            ("7.15.4", [("All", ""), ("< 5.1.0", "5.1.0")], False),
        ):
            with self.subTest(version=version, ranges=ranges):
                self.assertIs(affected(version, ranges), hit)
