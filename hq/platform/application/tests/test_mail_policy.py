"""The policies a domain publishes about its own mail, read and written back.

Every record here is a real shape (the quoting DNS carries, the split strings
a long TXT arrives in, the tags nobody models) because the one thing an editor
must never do is publish something other than what the operator chose.
"""

from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.markup_testing import select, with_class
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.testing import declare, operator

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


class DmarcReadingTests(SimpleTestCase):
    def test_a_record_is_read_as_its_tags(self):
        cases = (
            ('"v=DMARC1; p=reject; sp=reject; rua=mailto:box@example.com"', {"p": "reject", "sp": "reject"}),
            # DNS splits a long TXT into quoted chunks; joined they are one policy.
            ('"v=DMARC1; p=quarantine; " "rua=mailto:box@example.com"', {"p": "quarantine"}),
            ("V=DMARC1;P=reject", {"p": "reject"}),
        )
        for record, expected in cases:
            with self.subTest(record):
                tags = parse_dmarc(record)
                self.assertLessEqual(expected.items(), tags.items())
                if "rua" in record:
                    self.assertEqual(tags["rua"], "mailto:box@example.com")


class DmarcWritingTests(SimpleTestCase):
    def test_a_round_trip_publishes_what_was_read(self):
        original = "v=DMARC1; p=reject; sp=reject; rua=mailto:box@example.com"

        self.assertEqual(compose_dmarc(parse_dmarc(original)), original)

    def test_the_version_leads_whatever_order_the_tags_arrived_in(self):
        composed = compose_dmarc({"p": "none", "pct": "25", "v": "DMARC1"})

        self.assertTrue(composed.startswith("v=DMARC1;"))
        self.assertIn("pct=25", composed)

    def test_a_tag_this_module_does_not_model_survives_the_edit(self):
        """An editor that drops what it does not understand deletes policy."""

        composed = compose_dmarc(parse_dmarc("v=DMARC1; p=reject; fo=1; ri=3600"))

        self.assertIn("fo=1", composed)
        self.assertIn("ri=3600", composed)

    def test_a_default_is_not_written_out(self):
        self.assertNotIn("pct=", compose_dmarc({"p": "reject", "pct": "100"}))


class DmarcExplanationTests(SimpleTestCase):
    def test_the_policy_reads_as_what_happens_to_forged_mail(self):
        said = describe_dmarc("v=DMARC1; p=reject; rua=mailto:box@example.com")

        self.assertIn("Mail that fails checks is rejected outright.", said)
        self.assertIn("Subdomains follow the same rule.", said)

    def test_monitoring_only_with_nowhere_to_report_says_both(self):
        """Without reports there is no way to tighten safely, so it is named."""

        said = " ".join(describe_dmarc("v=DMARC1; p=none"))

        self.assertIn("delivered anyway", said)
        self.assertIn("nothing shows who sends as this domain", said)

    def test_a_partial_rollout_is_not_silently_read_as_full_enforcement(self):
        said = describe_dmarc("v=DMARC1; p=reject; pct=25")

        self.assertIn("25%", " ".join(said))

    def test_something_that_is_not_dmarc_describes_nothing(self):
        self.assertEqual(describe_dmarc("v=spf1 include:example.com -all"), ())


class SpfTests(SimpleTestCase):
    def test_a_policy_is_read_as_its_terms(self):
        policy = parse_spf('"v=spf1 include:mail.example.net -all"')

        self.assertTrue(policy.valid)
        self.assertEqual(policy.terms[0].mechanism, "include")
        self.assertEqual(policy.terms[0].argument, "mail.example.net")

    def test_the_last_word_decides_everyone_else(self):
        cases = (
            ("v=spf1 include:a.example -all", "rejected"),
            ("v=spf1 include:a.example ~all", "soft"),
            ("v=spf1 +all", "forgeries get through"),
            ("v=spf1 include:a.example", "says nothing"),
            ("v=spf1 -all", "any sender is rejected"),
        )
        for record, said in cases:
            with self.subTest(record):
                self.assertIn(said, parse_spf(record).default_result)

    def test_lookups_are_counted_because_one_past_the_limit_fails_silently(self):
        over = parse_spf("v=spf1 " + " ".join(f"include:h{i}.example" for i in range(SPF_LOOKUP_LIMIT + 1)) + " -all")
        inside = parse_spf("v=spf1 include:mail.example.net -all")

        self.assertEqual(over.lookups, SPF_LOOKUP_LIMIT + 1)
        self.assertTrue(over.over_limit)
        self.assertLessEqual(inside.lookups, SPF_LOOKUP_LIMIT)
        self.assertFalse(inside.over_limit)

    def test_terms_that_cost_nothing_are_not_counted(self):
        """ip4 and ip6 need no lookup, so a long list of them is fine."""

        policy = parse_spf("v=spf1 " + " ".join(f"ip4:192.0.2.{i}" for i in range(20)) + " -all")

        self.assertEqual(policy.lookups, 0)

    def test_a_round_trip_publishes_what_was_read(self):
        original = "v=spf1 include:mail.example.net -all"

        self.assertEqual(compose_spf(parse_spf(original).terms), original)

    def test_something_that_is_not_spf_is_not_read_as_one(self):
        self.assertFalse(parse_spf("v=DMARC1; p=reject").valid)

    def test_the_senders_form_draws_what_an_unlisted_sender_meets_as_published(self):
        from hq.domains.control_plane.forms import MailSendersForm

        def chosen(record):
            return MailSendersForm(policy=parse_spf(record))["default"].initial

        # No record stops nobody; a record with no all term leaves them neutral.
        self.assertEqual((chosen(""), chosen("v=spf1 include:example.net"), chosen("v=spf1 ~all")), ("+", "?", "~"))


class SendersTests(SimpleTestCase):
    def test_a_domain_that_lets_nobody_send_says_nobody(self):
        self.assertEqual(_senders(parse_spf("v=spf1 -all")), "Nobody")

    def test_the_all_term_is_not_counted_as_a_sender(self):
        self.assertEqual(_senders(parse_spf("v=spf1 include:example.net -all")), "1 rule")


class ReceivingTests(SimpleTestCase):
    def mx(self, content, priority=0):
        return SimpleNamespace(record_type="MX", content=content, priority=priority)

    def test_a_null_mx_says_the_domain_takes_no_mail_on_purpose(self):
        section = _receiving((self.mx("."),))

        self.assertEqual(section.answer, "None, on purpose")
        self.assertNotIn("mail server", section.detail)
        self.assertTrue(section.null_mx)
        # No mail service set a record that says there is none.
        self.assertEqual(section.source, "")

    def test_mail_servers_are_named_and_counted(self):
        section = _receiving((self.mx("mx1.example.net", 10), self.mx("mx2.example.net", 20)))

        self.assertEqual(section.answer, "mx1.example.net, mx2.example.net")
        self.assertIn("2 mail servers", section.detail)
        self.assertFalse(section.null_mx)

    def test_no_mx_says_mail_goes_nowhere(self):
        self.assertEqual(_receiving(()).answer, "Nobody")


@override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True)
class MailPageTests(TestCase):
    """The page that publishes a policy, and what it must never publish.

    Publishing needs the deployment's public-DNS switch, the same gate every
    other record change goes through. Enabled here deliberately: without it
    these tests would pass by never writing anything.
    """

    def setUp(self):
        from hq.platform.core.testing import managing_everything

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

    def test_the_page_reads_the_policy_in_english(self):
        response = self.client.get(self.url)

        self.assertContains(response, "delivered anyway")
        self.assertContains(response, "Senders (SPF)")

    def test_tightening_the_policy_publishes_it_and_keeps_what_the_form_does_not_model(self):
        """`fo` is not on the form. Saving must not delete it."""

        self.client.post(
            self.url,
            form_keyed({"section": "dmarc", "p": "reject", "sp": "", "rua": "mailto:box@example.com", "pct": "100"}),
        )
        content = ManagedResource.objects.get(key="dmarc").spec["content"]

        self.assertIn("p=reject", content)
        self.assertIn("fo=1", content)

    def test_a_policy_saved_over_a_change_made_since_the_page_was_drawn_is_refused(self):
        drawn = self.client.get(self.url).context["failures_form"]["expected_updated_at"].value()
        record = ManagedResource.objects.get(key="dmarc")
        record.spec = {**record.spec, "ttl": 300}
        record.save()

        response = self.client.post(
            self.url, form_keyed({"section": "dmarc", "p": "reject", "pct": "100", "expected_updated_at": drawn})
        )

        self.assertGreaterEqual(response.status_code, 400)
        record.refresh_from_db()
        self.assertEqual((record.spec["ttl"], "p=none" in record.spec["content"]), (300, True))

    def test_senders_are_composed_rather_than_typed(self):
        self.client.post(
            self.url,
            form_keyed({"section": "spf", "rule": ["include:example.net", "include:other.example"], "default": "~"}),
        )
        content = ManagedResource.objects.get(key="spf").spec["content"]

        self.assertIn("include:other.example", content)
        self.assertTrue(content.rstrip('"').endswith("~all"))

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

    def test_the_sender_policy_always_ends_with_a_decision(self):
        """Without a final `all`, unlisted senders are simply unhandled."""

        self.client.post(self.url, form_keyed({"section": "spf", "rule": ["include:example.net"], "default": "-"}))

        self.assertIn("-all", ManagedResource.objects.get(key="spf").spec["content"])

    def test_only_a_sender_that_is_there_can_be_removed(self):
        response = self.client.get(self.url)

        # The one sender the record lists, then the blank row for adding one.
        self.assertEqual(len(with_class(response, "name-list-row")), 2)
        # The template's button is the one a row added later takes.
        self.assertEqual(len([button for button in select(response, "data-name-list-remove") if not button.inert]), 1)

    def test_a_policy_past_all_failing_mail_is_refused_beside_its_field_as_sent(self):
        before = ManagedResource.objects.get(key="dmarc").spec["content"]
        response = self.client.post(
            self.url, form_keyed({"section": "dmarc", "p": "reject", "rua": "mailto:box@example.com", "pct": "150"})
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors["pct"])
        sent = response.context["failures_form"]
        self.assertEqual((sent["p"].value(), sent["pct"].value()), ("reject", "150"))
        self.assertEqual(ManagedResource.objects.get(key="dmarc").spec["content"], before)

    def test_an_answer_for_other_senders_the_page_never_offers_is_refused(self):
        before = ManagedResource.objects.get(key="spf").spec["content"]
        response = self.client.post(
            self.url, form_keyed({"section": "spf", "rule": ["include:example.net"], "default": "x"})
        )

        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors["default"])
        self.assertEqual(ManagedResource.objects.get(key="spf").spec["content"], before)

    @override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=False)
    def test_a_publish_the_record_refuses_is_said_over_the_form_as_sent(self):
        before = ManagedResource.objects.get(key="spf").spec["content"]
        response = self.client.post(
            self.url, form_keyed({"section": "spf", "rule": ["include:other.example"], "default": "~"})
        )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].non_field_errors())
        self.assertContains(response, 'value="include:other.example"', status_code=response.status_code)
        self.assertEqual(ManagedResource.objects.get(key="spf").spec["content"], before)


class SigningTests(SimpleTestCase):
    def dkim(self, selector, key="MIIBIjANBg"):
        return SimpleNamespace(
            name=f"{selector}._domainkey.example.com", record_type="TXT", content=f'"v=DKIM1; k=rsa; p={key}"'
        )

    def test_the_keys_that_sign_are_named(self):
        answer, detail = _signing((self.dkim("s1"), self.dkim("s2")))

        self.assertEqual(answer, "2 keys")
        self.assertIn("s1", detail)
        self.assertIn("s2", detail)

    def test_an_empty_key_signs_nothing_and_is_not_counted_as_one(self):
        answer, detail = _signing((self.dkim("*", key=""),))

        self.assertEqual(answer, "Nothing, on purpose")
        self.assertNotIn("*", detail)

    def test_no_record_says_nothing_signs(self):
        self.assertEqual(_signing(())[0], "Nothing")
