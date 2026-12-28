"""The mark each page of a throwaway HQ of example data carries; image:verify:trial holds what a trial refuses."""

from django.test import TestCase, override_settings
from django.urls import reverse

from hq.platform.application.markup_testing import with_class
from hq.platform.core.testing import operator


class MarkTests(TestCase):
    def test_a_page_says_its_data_is_an_example_only_on_a_throwaway_hq_seeded_with_one(self):
        operator(self.client, "op")
        for account, seed, marked in (
            ("op", "showcase", True),
            ("op", "empty", False),
            # A set named in the environment of an HQ that is no throwaway.
            ("", "showcase", False),
        ):
            with (
                self.subTest(account=account, seed=seed),
                override_settings(SEVERINO_SCRATCH_ACCOUNT=account, SEVERINO_SCRATCH_SEED=seed),
            ):
                page = self.client.get(reverse("projects:list"))
                self.assertEqual(
                    ["Example data" in mark.words for mark in with_class(page, "demo-about")], [True] * marked
                )
