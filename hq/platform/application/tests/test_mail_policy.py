"""The policies a domain publishes about its own mail, read and written back.

Every record here is a real shape (the quoting DNS carries, the split strings
a long TXT arrives in, the tags nobody models) because the one thing an editor
must never do is publish something other than what the operator chose.
"""

from types import SimpleNamespace

from django.core.exceptions import NON_FIELD_ERRORS
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.forms import MailSendersForm
from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import declare, managing_everything, operator

from ..mail_policy import (
    SPF_LOOKUP_LIMIT,
    _receiving,
    _senders,
    _signing,
    compose_dmarc,
    compose_spf,
    describe_dmarc,
    parse_dmarc,
    parse_spf,
)


class DmarcTests(SimpleTestCase):
    def test_a_record_is_read_as_its_tags_and_written_back_as_it_was(self):
        original = "v=DMARC1; p=reject; sp=reject; rua=mailto:box@example.com; fo=1; ri=3600"
        # DNS splits a long TXT into quoted chunks; joined they are one policy.
        split = '"v=DMARC1; p=reject; sp=reject; " "rua=mailto:box@example.com; fo=1; ri=3600"'

        for record in (original, f'"{original}"', split):
            with self.subTest(record):
                # A tag no form models is policy all the same.
                self.assertEqual(compose_dmarc(parse_dmarc(record)), original)
        self.assertEqual(parse_dmarc("V=DMARC1;P=reject")["p"], "reject")
        # The version leads whatever order the tags arrived in, and a default is not written out.
        self.assertEqual(compose_dmarc({"p": "none", "pct": "25", "v": "DMARC1"}), "v=DMARC1; p=none; pct=25")
        self.assertEqual(compose_dmarc({"p": "reject", "pct": "100"}), "v=DMARC1; p=reject")

    def test_what_a_policy_leaves_open_is_said(self):
        for record, said in (
            # A receiver reads the policy in any case.
            ("v=DMARC1; p=None", "delivered anyway"),
            # Without reports there is no way to tighten safely.
            ("v=DMARC1; p=none", "nothing shows who sends as this domain"),
            # A partial rollout is not full enforcement.
            ("v=DMARC1; p=reject; pct=25", "25%"),
        ):
            with self.subTest(said):
                self.assertIn(said, " ".join(describe_dmarc(record)))
        self.assertEqual(describe_dmarc("v=spf1 include:example.com -all"), ())
        # Reports to a domain that takes no mail are not said to be sent.
        reported = "v=DMARC1; p=reject; rua=mailto:box@example.com!10m"
        self.assertIn("do not arrive", " ".join(describe_dmarc(reported, ["example.com"])))
        self.assertNotIn("do not arrive", " ".join(describe_dmarc(reported, ["example.net"])))


class SpfTests(SimpleTestCase):
    def test_a_policy_is_written_back_as_read_and_its_last_word_decides_everyone_else(self):
        for record, said in (
            ("v=spf1 include:a.example -all", "fails SPF"),
            ("v=spf1 include:a.example ~all", "soft"),
            ("v=spf1 all", "passes SPF"),
            ("v=spf1 include:a.example", "says nothing"),
            ("v=spf1 -all", "any sender fails"),
            # What the record does not decide, the one it redirects to does.
            ("v=spf1 +A/24 Include:a.example redirect=b.example", "record of b.example"),
        ):
            with self.subTest(record):
                policy = parse_spf(f'"{record}"')
                self.assertTrue(policy.valid)
                self.assertIn(said, policy.default_result)
                self.assertEqual(compose_spf(policy.terms), record)
        self.assertFalse(parse_spf("v=DMARC1; p=reject").valid)
        # The senders form draws it as published: no record, and one with no all term, leave them neutral.
        for record, chosen in (("", "?"), ("v=spf1 include:example.net", "?"), ("v=spf1 ~all", "~")):
            self.assertEqual(MailSendersForm(policy=parse_spf(record))["default"].initial, chosen)

    def test_only_terms_that_cost_a_lookup_count_toward_the_limit_past_which_all_fail(self):
        def policy(term, count):
            return parse_spf("v=spf1 " + " ".join(term.format(i) for i in range(count)) + " -all")

        for found, lookups, over in (
            (policy("include:h{}.example", SPF_LOOKUP_LIMIT), SPF_LOOKUP_LIMIT, False),
            (policy("include:h{}.example", SPF_LOOKUP_LIMIT + 1), SPF_LOOKUP_LIMIT + 1, True),
            (policy("ip4:192.0.2.{}", 20), 0, False),
            # A prefix length or a redirect in force is a lookup all the same; an all term voids the redirect.
            (parse_spf("v=spf1 a/24 mx/24 redirect=b.example"), 3, False),
            (parse_spf("v=spf1 a/24 mx/24 -all redirect=b.example"), 2, False),
        ):
            with self.subTest(lookups=lookups):
                self.assertEqual((found.lookups, found.over_limit), (lookups, over))


class SummaryTests(SimpleTestCase):
    """A record that says "none" is told from no record, and from one that names somebody."""

    def test_who_receives_sends_and_signs(self):
        def mx(content, priority=0):
            return SimpleNamespace(record_type="MX", content=content, priority=priority)

        def dkim(selector, key):
            return SimpleNamespace(
                name=f"{selector}._domainkey.example.com", record_type="TXT", content=f'"v=DKIM1; k=rsa; p={key}"'
            )

        for said, expected in (
            (_receiving(()).answer, "Nobody"),
            (_receiving((mx("."),)).answer, "None (intentional)"),
            (_receiving((mx("mx1.example.net", 10), mx("mx2.example.net", 20))).answer, "example.net"),
            (_senders(parse_spf("v=spf1 -all")), "Nobody"),
            (_senders(parse_spf("v=spf1 redirect=b.example")), "Set by b.example"),
            (_senders(parse_spf("v=spf1 include:example.net -all")), "1 rule"),
            (_signing(())[0], "Nothing"),
            (_signing((dkim("*", ""),))[0], "None (intentional)"),
            (_signing((dkim("s1", "MIIBIjANBg"), dkim("s2", "MIIBIjANBg")))[0], "2 keys"),
        ):
            self.assertEqual(said, expected)
        # No mail service set a record that says there is none.
        self.assertEqual(_receiving((mx("."),)).source, "")


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class MailPageTests(TestCase):
    """The page that publishes a policy, and what it must never publish.

    Publishing needs the deployment's public-DNS switch, the same gate every
    other record change goes through. Enabled here deliberately: without it
    these tests would pass by never writing anything.
    """

    def setUp(self):
        managing_everything()
        for key, name, content, priority in (
            ("mx1", "example.com", "mx01.mail.example.net", 10),
            ("spf", "example.com", '"v=spf1 include:example.net -all"', None),
            ("dmarc", "_dmarc.example.com", '"v=DMARC1; p=none; rua=mailto:box@example.com; fo=1"', None),
            # A subdomain's own policies, which no save of the domain's rewrites.
            ("notify-spf", "bounce.notify.example.com", '"v=spf1 include:mail.example.org ~all"', None),
            ("notify-dmarc", "_dmarc.notify.example.com", '"v=DMARC1; p=quarantine"', None),
        ):
            declare(
                key,
                "cloudflare.dns_record",
                {
                    "zone": "example.com",
                    "name": name,
                    "record_type": "MX" if priority else "TXT",
                    "content": content,
                    "priority": priority,
                    "proxied": False,
                    "ttl": 1,
                },
                enabled=True,
            )
        declare("zone", "cloudflare.zone", {"zone": "example.com"}, enabled=True)
        self.user = operator(self.client)
        self.url = reverse("zones:mail", kwargs={"zone": "example.com"})

    def content(self, key):
        return ManagedResource.objects.get(key=key).spec["content"]

    def test_a_saved_policy_is_published_with_what_its_form_does_not_model(self):
        self.client.post(
            self.url,
            form_keyed({"section": "dmarc", "p": "reject", "sp": "", "rua": "mailto:box@example.com", "pct": "100"}),
        )
        self.client.post(
            self.url,
            form_keyed({"section": "spf", "rule": ["include:example.net", "include:other.example"], "default": "~"}),
        )

        self.assertIn("p=reject", self.content("dmarc"))
        self.assertIn("fo=1", self.content("dmarc"))
        self.assertEqual(self.content("spf").strip('"'), "v=spf1 include:example.net include:other.example ~all")

    def test_a_policy_that_redirects_keeps_its_redirect_when_a_sender_is_added(self):
        record = ManagedResource.objects.get(key="spf")
        record.spec = {**record.spec, "content": '"v=spf1 redirect=b.example"'}
        record.save()

        self.client.post(self.url, form_keyed({"section": "spf", "rule": ["include:example.net"]}))

        self.assertEqual(self.content("spf").strip('"'), "v=spf1 include:example.net redirect=b.example")

    def test_a_policy_saved_over_a_change_made_since_the_page_was_drawn_is_refused(self):
        drawn = self.client.get(self.url).context["form"]["expected_updated_at"].value()
        record = ManagedResource.objects.get(key="dmarc")
        record.spec = {**record.spec, "ttl": 300}
        record.save()

        response = self.client.post(
            self.url, form_keyed({"section": "dmarc", "p": "reject", "pct": "100", "expected_updated_at": drawn})
        )

        self.assertGreaterEqual(response.status_code, 400)
        record.refresh_from_db()
        self.assertEqual((record.spec["ttl"], "p=none" in record.spec["content"]), (300, True))

    def test_a_domain_without_a_policy_publishes_its_own_and_leaves_its_subdomains(self):
        subdomains = {key: ManagedResource.objects.get(key=key).spec for key in ("notify-spf", "notify-dmarc")}
        ManagedResource.objects.filter(key__in=["spf", "dmarc"]).delete()

        self.client.post(self.url, form_keyed({"section": "spf", "rule": ["include:example.net"], "default": "-"}))
        self.client.post(self.url, form_keyed({"section": "dmarc", "p": "reject", "pct": "100"}))

        self.assertEqual({key: ManagedResource.objects.get(key=key).spec for key in subdomains}, subdomains)
        published = {
            each.spec["name"]: each.spec["content"]
            for each in ManagedResource.objects.filter(kind="cloudflare.dns_record").exclude(key__in=subdomains)
            if each.spec["record_type"] == "TXT"
        }
        self.assertIn("-all", published["example.com"])
        self.assertIn("p=reject", published["_dmarc.example.com"])

    def test_an_answer_the_policy_or_the_record_refuses_is_said_beside_the_form_as_sent(self):
        before = self.content("dmarc"), self.content("spf")
        share = {"section": "dmarc", "p": "reject", "rua": "mailto:box@example.com", "pct": "150"}
        unlisted = {"section": "spf", "rule": ["include:other.example"], "default": "x"}
        for sent, field, publishing in (
            (share, "pct", True),
            (unlisted, "default", True),
            (unlisted | {"default": "~"}, NON_FIELD_ERRORS, False),
        ):
            with self.subTest(field), self.settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=publishing):
                response = self.client.post(self.url, form_keyed(sent))

                self.assertGreaterEqual(response.status_code, 400)
                self.assertTrue(response.context["form"].errors[field])
                kept = sent.get("pct") or sent["rule"][0]
                self.assertContains(response, f'value="{kept}"', status_code=response.status_code)
        self.assertEqual((self.content("dmarc"), self.content("spf")), before)
