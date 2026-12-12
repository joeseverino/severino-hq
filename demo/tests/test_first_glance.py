"""The estates the demo is built from settle to what they leave on purpose."""

from django.test import TestCase, tag

from demo import first_glance
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import as_production


# The demo is development tooling no image ships, so its tests run in lint:source.
@tag("source")
class SettleTests(TestCase):
    def test_each_estate_settles(self):
        """A change that leaves the demo's queue unsettled fails here, where fast
        runs it, before the demo's build."""

        with as_production():
            for seed, owner in seeds.each_built(first_glance.ESTATES):
                with self.subTest(seed=seed):
                    first_glance.settle(owner)
