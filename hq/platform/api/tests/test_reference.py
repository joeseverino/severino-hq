"""The API reference page: the operator's, under HQ's policy, from a pinned bundle."""

import hashlib
import re
from functools import cache
from pathlib import Path

from django.conf import settings
from django.templatetags.static import static
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse

from hq.platform.application.markup_testing import select
from hq.platform.core.testing import operator

from ..openapi import document

STATIC = Path(settings.BASE_DIR) / "static"
VENDOR = STATIC / "vendor" / "scalar"


@cache
def _source(*parts: str) -> str:
    return STATIC.joinpath(*parts).read_text(encoding="utf-8")


def _uncommented(source: str) -> str:
    return re.sub(r"/\*.*?\*/|^\s*//[^\n]*", " ", source, flags=re.DOTALL | re.MULTILINE)


def _directives(policy: str) -> set[str]:
    """Each directive, its nonce read as the one placeholder: every response draws its own."""

    return {re.sub(r"'nonce-[^']+'", "'nonce'", " ".join(part.split())) for part in policy.split(";") if part.strip()}


class ReferencePageTests(TestCase):
    def setUp(self):
        self.url = reverse("api_reference:reference")

    def _sign_in(self):
        operator(self.client)

    def test_the_operator_gets_the_page_pointing_at_the_document(self):
        self._sign_in()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'data-url="{reverse("hq_api:openapi")}"')
        # Through the storage: collected and DEBUG off, the names are hashed.
        self.assertContains(response, static("vendor/scalar/standalone.js"))
        self.assertContains(response, static("js/api-reference.js"))
        self.assertContains(response, static("css/api-reference.css"))
        # Something is said while the bundle loads, outside what it mounts on,
        # and if it never does, where the document itself is.
        (status,) = [line for line in select(response, "role", "status") if "data-announcer" not in line.attrs]
        (mount,) = select(response, "data-url")
        self.assertIn("Loading the reference.", status.text)
        self.assertIn(reverse("hq_api:openapi"), status.text)
        self.assertEqual(mount.text.strip(), "")

    def test_it_sends_hqs_policy_relaxed_only_for_the_viewer(self):
        """The one exception to the policy, pinned.

        Scalar writes strings into innerHTML, so the two Trusted Types
        directives go; its CodeMirror writes a <style> it cannot nonce, so
        style elements are admitted inline, under no nonce that would void
        it. Nothing else: no inline script, no eval, no origin but this one,
        and its scripts run through the page's nonce.
        """

        self._sign_in()
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, f'href="{self.url}"')
        application = dashboard["Content-Security-Policy"]
        page = self.client.get(self.url)["Content-Security-Policy"]
        removed = {d.split()[0] for d in _directives(application) - _directives(page)}
        self.assertEqual(removed, {"require-trusted-types-for", "trusted-types", "style-src-elem"})
        (styles,) = (d for d in _directives(application) if d.startswith("style-src-elem "))
        self.assertEqual(_directives(page) - _directives(application), {f"{styles} 'unsafe-inline'"})
        # CSP Level 3 voids 'unsafe-inline' in a directive that also names a nonce or a hash.
        self.assertNotRegex(styles, "'(nonce|sha)")
        self.assertIn("script-src 'nonce' 'strict-dynamic' 'self'", _directives(page))
        self.assertNotIn("unsafe-eval", page)


@tag("source")
class VendoredBundleTests(SimpleTestCase):
    """The vendored reference bundle against its recorded digest."""

    def test_the_vendored_bundle_is_the_recorded_one(self):
        recorded = dict(line.split(": ", 1) for line in (VENDOR / "UPSTREAM").read_text(encoding="utf-8").splitlines())
        digest = hashlib.sha256((VENDOR / "standalone.js").read_bytes()).hexdigest()
        self.assertEqual(digest, recorded["sha256"])


@tag("source")
class ReferenceConfigurationTests(SimpleTestCase):
    """What the page asks of the viewer: a name the bundle or the document no
    longer has would vanish from the page and fail nothing else."""

    def setUp(self):
        self.script = _uncommented(_source("js", "api-reference.js"))
        self.bundle = _source("vendor", "scalar", "standalone.js")

    def test_nothing_reaches_the_vendor_and_no_token_is_asked_for_or_kept(self):
        # No address but this origin's, and no proxy to send a request through.
        refused = r"https?:|proxyUrl|pluginUrls|cdn|persistAuth|authentication"
        self.assertEqual(re.findall(refused, self.script), [])

    def test_every_name_handed_to_the_bundle_is_one_it_reads(self):
        sheet = _uncommented(_source("css", "api-reference.css"))
        variables = set(re.findall(r"^\s*(--scalar-[\w-]+):", sheet, flags=re.MULTILINE))
        options = set(re.findall(r"^    (?:\.\.\.\(theme \? \{ )?(\w+):", self.script, flags=re.MULTILINE))
        for handed, fewest, suffix in ((variables, 40, ""), (options, 12, ":")):
            self.assertGreater(len(handed), fewest)
            self.assertEqual({name for name in handed if f"{name}{suffix}" not in self.bundle}, set())

    def test_every_field_it_shows_is_one_an_operation_carries(self):
        (listed,) = re.findall(r"showExtensions: \[([^\]]*)\]", self.script)
        shown = set(re.findall(r'"(x-[\w-]+)"', listed))
        self.assertTrue(shown)
        carried = {key for item in document()["paths"].values() for operation in item.values() for key in operation}
        self.assertLessEqual(shown, carried)

    def test_every_stock_sentence_for_a_type_is_said_as_nothing(self):
        """Each sentence the bundle gives an undescribed type or format is one the page blanks."""

        (stock,) = re.findall(r"\{integer:\{_default:`schema\.typeInteger`.*?\}\}", self.bundle)
        keys = set(re.findall(r"`schema\.(\w+)`", stock))
        self.assertIn("formatDateTime", keys)
        (listed,) = re.findall(r"STOCK_SENTENCES = \[([^\]]*)\]", self.script)
        self.assertEqual(set(re.findall(r'"(\w+)"', listed)), keys)
