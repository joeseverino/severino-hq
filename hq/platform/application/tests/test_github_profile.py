from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.platform.application.markup_testing import followed, select, text
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import LinkedAccount

from .. import github_profile
from ..cadence_testing import controller_arrived
from ..derivation_testing import frozen
from ..freshness import RETRY_AFTER, cadence
from ..inventory import record_inventory
from ..inventory_testing import whole_sweep
from ..report_testing import refused_part
from ..sections import watching
from ..sweep_verdict import sweep_due

PROFILE_EVERY = cadence(github_profile.KIND).every


def tips(response):
    """The lines every tooltip on the page says on hover."""

    return [line for element in select(response, "data-tip") for line in element.attrs["data-tip"].splitlines()]


PROFILE = {
    "login": "example-user",
    "name": "Example User",
    "bio": "Builds things",
    "url": "https://github.com/example-user",
    "followers": 3,
    "following": 4,
    "public_repos": 5,
    "avatar": "",
    "starred": 1,
    "watched": [
        {
            "name": "example/tool",
            "url": "https://github.com/example/tool",
            "description": "A tool",
            "language": "Go",
            "stars": 10,
            "starred_at": "2026-09-20T00:00:00Z",
            "release": {
                "tag": "v1.2.0",
                "url": "https://github.com/example/tool/releases/v1.2.0",
                "published_at": timezone.now().isoformat(),
            },
            "advisories": [
                {
                    "id": "CVE-2026-0001",
                    "severity": "high",
                    "summary": "A flaw",
                    "url": "https://github.com/advisories/GHSA-x",
                    "published_at": timezone.now().isoformat(),
                }
            ],
        }
    ],
}


def hold(profile=PROFILE, *, at=None, **fields):
    """Store a ``github.profile`` reading as a sweep would have."""

    snapshot, _ = ProviderInventory.objects.update_or_create(
        kind=github_profile.KIND,
        defaults={
            "records": [profile] if profile else [],
            "observed_at": at or timezone.now(),
            "read_at": at or timezone.now(),
            **fields,
        },
    )
    return snapshot


class ProfileCase(TestCase):
    def setUp(self):
        # A controller that reached this HQ a moment ago, so a read asked of it is waiting on it.
        controller_arrived()
        self.user = get_user_model().objects.create_user("operator", is_staff=True)
        LinkedAccount.objects.create(user=self.user, provider="github", login="example-user")


class PlanTests(ProfileCase):
    """HQ holds the profile's clock: the controller reads when the plan says."""

    def test_a_profile_is_due_when_unread_past_its_clock_or_asked_for(self):
        def due():
            return github_profile.plan()["due"]

        self.assertEqual(github_profile.plan(), {"accounts": ["example-user"], "due": True})
        hold(at=timezone.now() - PROFILE_EVERY)
        self.assertTrue(due())
        hold()
        self.assertFalse(due())

        asked = github_profile.request_read(github_profile.ProfileReadCommand("example-user"))

        self.assertTrue(due())
        self.assertEqual((asked["standing"]["state"], github_profile.standing().state), ("queued", "queued"))
        LinkedAccount.objects.all().delete()
        self.assertEqual(github_profile.plan(), {"accounts": [], "due": False})

    def test_a_read_that_failed_is_tried_again_on_its_own_clock_never_on_every_sweep(self):
        failed = {"reachable": False, "error": "GitHub API returned HTTP 502."}
        for first, arrange in (
            (False, lambda: hold(at=timezone.now() - PROFILE_EVERY, read_at=timezone.now(), **failed)),
            (True, lambda: hold(None, observed_at=None, **failed)),
        ):
            with self.subTest(first=first):
                arrange()
                self.assertFalse(github_profile.plan()["due"])
                with frozen(timezone.now() + RETRY_AFTER):
                    self.assertTrue(github_profile.plan()["due"])

    def test_the_profiles_own_age_never_makes_a_sweep_due(self):
        whole_sweep()
        hold(at=timezone.now() - PROFILE_EVERY * 2)

        self.assertFalse(sweep_due()["due"])


class IngestTests(TestCase):
    def record(self, **report):
        return record_inventory({github_profile.KIND: {"ok": True, "records": [], **report}})

    def test_a_sweep_that_carries_the_profile_moves_nothing_hq_holds_but_the_attempt_it_was_refused(self):
        before = hold(at=timezone.now() - RETRY_AFTER)

        self.assertEqual(self.record(carried=True)["recorded"], [])
        before.refresh_from_db()
        self.assertEqual(before.records, [PROFILE])
        self.assertLess(before.read_at, timezone.now() - RETRY_AFTER / 2)

        reason = "GitHub allows this address 2 more anonymous calls until 18:46 UTC"
        self.record(carried=True, refused_parts=[refused_part("", reason=reason)])
        before.refresh_from_db()
        self.assertEqual(before.records, [PROFILE])
        self.assertEqual(before.refused_parts[0]["reason"], reason)
        self.assertGreater(before.read_at, timezone.now() - RETRY_AFTER / 2)

    def test_the_newest_star_leads_whatever_order_the_reading_held(self):
        (repo,) = PROFILE["watched"]
        stars = [
            {**repo, "name": name, "starred_at": at}
            for name, at in (("older", "2026-01-02T00:00:00Z"), ("newer", "2026-03-04T00:00:00Z"))
        ]
        hold({**PROFILE, "watched": stars})

        # GitHub's login is one in any case.
        found = github_profile.profile("Example-User")
        self.assertEqual([each["name"] for each in found["watched"]], ["newer", "older"])


class PageTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def page(self):
        return self.client.get(reverse("watching"))

    def test_it_says_how_to_link_an_account_and_offers_the_first_read_of_one(self):
        unread = self.page()
        self.assertContains(unread, "Not read from GitHub yet.")
        self.assertContains(unread, reverse("watching_refresh"))

        LinkedAccount.objects.all().delete()
        unlinked = self.page()
        self.assertContains(unlinked, "No GitHub account is linked to your sign-in.")
        self.assertNotContains(unlinked, reverse("watching_refresh"))

    def test_a_refresh_is_followed_until_the_read_lands_or_is_refused(self):
        hold()
        self.client.post(reverse("watching_refresh"), form_keyed())
        self.assertEqual(followed(self.page()), ["estate"])

        hold({**PROFILE, "followers": 4})
        self.assertEqual(followed(self.page()), [])

        hold(reachable=False, error="GitHub profile: provider answered 502")
        self.assertTrue(select(self.page(), "data-ask-state", "failed"))
        self.assertContains(self.page(), "GitHub profile: provider answered 502")

    def test_it_is_clearly_your_profile_and_the_app_reading_your_repositories_is_a_second_proof(self):
        hold()
        ProviderInventory.objects.create(
            kind="github.repository",
            reachable=True,
            connected=True,
            observed_at=timezone.now(),
            records=[
                {"connection_ref": "github", "repository": "example-user/tool", "private": True},
                {"connection_ref": "github", "repository": "someone-else/thing"},
            ],
        )

        response = self.page()

        self.assertIn("@example-user", text(response))
        self.assertLessEqual(
            {
                "This is your GitHub account, according to your sign-in.",
                "HQ's GitHub App is installed on it.",
            },
            set(tips(response)),
        )
        self.assertContains(response, "Reading 1 of your repositories")
        self.assertNotContains(response, "someone-else/thing")
        # The advisory says what it is about, where a phone can read it.
        self.assertContains(response, "A flaw")

    def test_the_dashboard_card_counts_what_is_new_of_a_profile_a_sign_in_names(self):
        hold()
        ((label, count),) = [(card["label"].words, card["label"].count) for card in watching()]
        self.assertEqual((label, count), ("Starred advisory", 1))

        LinkedAccount.objects.all().delete()
        self.assertEqual(watching(), ())
