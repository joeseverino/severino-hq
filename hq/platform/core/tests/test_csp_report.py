"""The endpoint a browser reports a refused policy to: what it keeps, and how much a stranger can make it write."""

import json

from django.test import TestCase

from hq.platform.core.models import AuditLog


def _reports():
    return AuditLog.objects.filter(object_type="ContentSecurityPolicy")


class PolicyReportTests(TestCase):
    """The one boundary HQ cannot check from the inside."""

    def report(self, payload, content_type="application/csp-report"):
        """What HQ keeps of ``payload``: its directive and what was blocked, or nothing."""

        before = _reports().count()
        body = payload if isinstance(payload, str) else json.dumps(payload)
        # Answered alike whatever it decides, and with no session.
        self.assertEqual(self.client.post("/csp-report/", data=body, content_type=content_type).status_code, 204)
        if _reports().count() == before:
            return None
        kept = _reports().latest("id").metadata
        return kept["directive"], kept["blocked"]

    def violations(self, *bodies):
        """One Reporting API post of ``bodies``."""

        return self.report([{"type": "csp-violation", "body": body} for body in bodies], "application/reports+json")

    def test_each_browsers_shape_is_read(self):
        for shape, sent, kept in (
            (
                "csp-report",
                {"csp-report": {"effective-directive": "script-src", "blocked-uri": "https://evil.example/x.js"}},
                ("script-src", "https://evil.example"),
            ),
            (
                "the legacy violated-directive, with its value",
                {"csp-report": {"violated-directive": "style-src 'self'", "blocked-uri": "inline"}},
                ("style-src", "inline"),
            ),
            (
                "the Reporting API's list",
                [{"type": "csp-violation", "body": {"effectiveDirective": "img-src", "blockedURL": "inline"}}],
                ("img-src", "inline"),
            ),
            # As WebKit sends it to report-uri, for a directive the policy governs only by fallback.
            (
                "one report alone",
                {"type": "csp-violation", "body": {"effectiveDirective": "script-src-elem", "blockedURL": "inline"}},
                ("script-src-elem", "inline"),
            ),
        ):
            with self.subTest(shape):
                self.assertEqual(self.report(sent), kept)

    def test_what_names_no_directive_of_the_policy_is_discarded(self):
        for sent in (
            "not json",
            "[]",
            "{}",
            '"a"',
            {"csp-report": {}},
            {"csp-report": {"effective-directive": "made-up-src"}},
            {"csp-report": {"effective-directive": "report-uri"}},
            {"csp-report": {"effective-directive": "a" * 150}},
            {"csp-report": {"effective-directive": "a" * 32_000}},
            {"csp-report": {"effective-directive": "script-src", "sample": "a" * 32_000}},
        ):
            with self.subTest(sent=str(sent)[:60]):
                self.assertIsNone(self.report(sent))

    def test_what_was_blocked_is_kept_as_an_origin_or_a_keyword(self):
        cases = {
            "https://evil.example/a/b.js?q=1#f": "https://evil.example",
            "https://user:pw@evil.example:8443/x": "https://evil.example:8443",
            "http://[2001:db8::1]/x": "http://[2001:db8::1]",
            "inline": "inline",
            "EVAL": "eval",
            "data:image/png;base64,AAAA": "data",
            "blob:https://hq.example/uuid": "blob",
            "trusted-types-sink": "trusted-types-sink",
            "made-up-scheme:x": "",
        }
        for sent, kept in cases.items():
            with self.subTest(sent=sent):
                self.assertEqual(
                    self.violations({"effectiveDirective": "img-src", "blockedURL": sent}), ("img-src", kept)
                )
        for sample, kept in (("example-policy", " example-policy"), ("<b>no</b>", "")):
            with self.subTest(sample=sample):
                refused = {"effectiveDirective": "trusted-types", "blockedURL": "trusted-types-policy"}
                self.assertEqual(
                    self.violations({**refused, "sample": sample}), ("trusted-types", f"trusted-types-policy{kept}")
                )

    def test_a_violation_traced_to_an_extensions_file_is_not_kept(self):
        """HQ's own page refused reads as a failure; a password manager's style never does."""

        page, extension = "https://hq.example/static/js/fragment.js", "chrome-extension://abcdefgh/inject.js"
        inline = {"effectiveDirective": "style-src-elem", "blockedURL": "inline"}
        policy = {"effectiveDirective": "trusted-types", "blockedURL": "trusted-types-policy", "sample": "example"}
        for sent, kept in (
            (inline, True),
            (policy, True),
            ({**policy, "sample": "other", "sourceFile": page}, True),
            ({**inline, "sourceFile": "chrome-extension"}, False),
            ({**policy, "sourceFile": extension}, False),
            ({"effectiveDirective": "script-src-elem", "blockedURL": "moz-extension"}, False),
            ({"effective-directive": "img-src", "blocked-uri": "data", "source-file": "safari-web-extension"}, False),
        ):
            with self.subTest(sent=sent):
                self.assertEqual(self.violations(sent) is not None, kept)

    def test_a_stranger_writes_no_more_rows_than_the_cap_and_one_for_a_repeat(self):
        for _ in range(5):
            self.violations({"effectiveDirective": "script-src", "blockedURL": "inline"})
        self.assertEqual(_reports().count(), 1)

        def flood(start):
            for batch in range(start, start + 1_000, 10):
                self.violations(
                    *(
                        {"effectiveDirective": "img-src", "blockedURL": f"https://n{n}.example/x.png"}
                        for n in range(batch, batch + 10)
                    )
                )
            return _reports().count()

        first, second = flood(0), flood(1_000)

        self.assertGreater(first, 1)
        self.assertEqual(second, first)
        self.assertLessEqual(first, 100)
