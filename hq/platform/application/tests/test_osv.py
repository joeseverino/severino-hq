"""What OSV and an image's publisher say is vulnerable, and what fixes it."""

import json
from unittest import mock

import httpx2
from django.test import SimpleTestCase

from ..images import affected
from ..osv import OSVReadError, finding, matches, query_of
from .network import Response, answering


class MatchTests(SimpleTestCase):
    def test_a_package_is_asked_by_its_distributions_release_or_its_url_and_not_where_osv_cannot_match_it(self):
        docker = "pkg:golang/github.com/docker/docker@v28.5.1%2Bincompatible"
        for purl, query in {
            "pkg:apk/alpine/busybox@1.36.1-r0?os_name=alpine&os_version=3.19.4": {
                "package": {"ecosystem": "Alpine:v3.19", "name": "busybox"},
                "version": "1.36.1-r0",
            },
            "pkg:deb/debian/libssl3@3.0.11-1~deb12u1?distro=debian-12&upstream=openssl%403.0.11": {
                "package": {"ecosystem": "Debian:12", "name": "openssl"},
                "version": "3.0.11-1~deb12u1",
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

    def test_an_unreachable_osv_says_so(self):
        def unreachable(request):
            raise httpx2.ConnectError("no route to host")

        with answering(unreachable), self.assertRaisesMessage(OSVReadError, "Could not reach OSV"):
            matches(["pkg:npm/a@1"])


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

    def test_an_unrated_distribution_finding_stays_unrated(self):
        found = finding(
            {"id": "CVE-2", "affected": [{"package": {"name": "busybox"}, "ranges": []}]},
            "pkg:apk/alpine/busybox@1.36.1-r0?os_version=3.19",
        )

        self.assertEqual((found["package"], found["severity"], found["fixed"]), ("busybox", "", ()))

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
