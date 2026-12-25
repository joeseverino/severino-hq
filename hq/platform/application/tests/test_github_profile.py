from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.control_plane.reading_parts import clean_refused_parts
from hq.platform.application.markup_testing import select, text
from hq.platform.core.models import LinkedAccount

from .. import github_profile
from ..cadence_testing import controller_arrived
from ..freshness import cadence
from ..inventory import record_inventory
from ..report_testing import refused_part
from ..sections import watching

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


class IngestTests(TestCase):
    def record(self, **report):
        return record_inventory({github_profile.KIND: {"ok": True, "records": [], **report}})

    def test_a_sweep_that_carries_the_profile_moves_nothing_hq_holds_but_the_attempt_it_was_refused(self):
        unread = clean_refused_parts(github_profile.KIND, [refused_part("avatar", scope="example-user")])
        before = hold(at=timezone.now() - timedelta(hours=1), refused_parts=unread)

        self.assertEqual(self.record(carried=True)["recorded"], [])
        before.refresh_from_db()
        self.assertEqual(before.records, [PROFILE])
        self.assertLess(before.read_at, timezone.now() - timedelta(hours=1) / 2)

        reason = "GitHub allows this address 2 more anonymous calls until 18:46 UTC"
        for _again in range(2):
            self.record(carried=True, refused_parts=[refused_part("", reason=reason), *unread])
        before.refresh_from_db()
        self.assertEqual(before.records, [PROFILE])
        self.assertEqual(before.refused_parts[0]["reason"], reason)
        self.assertEqual(before.refused_parts[1:], unread)
        self.assertGreater(before.read_at, timezone.now() - timedelta(hours=1) / 2)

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
        self.assertContains(unread, f"kind={github_profile.KIND}")

        LinkedAccount.objects.all().delete()
        unlinked = self.page()
        self.assertContains(unlinked, "No GitHub account is linked to your sign-in.")
        self.assertNotContains(unlinked, f"kind={github_profile.KIND}")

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
