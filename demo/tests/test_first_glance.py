"""The estates the demo is built from settle to what they leave on purpose,
and pass HQ's security checks."""

from django.test import TestCase, tag

from demo import first_glance
from hq.platform.application.connections.catalog import connection_catalog
from hq.platform.application.security import web_principal
from hq.platform.application.security_checks import estate_security_checks
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import as_production


# The demo is development tooling no image ships, so its tests run in lint:source.
@tag("source")
class SettleTests(TestCase):
    def test_each_estate_settles(self):
        """A change that leaves the demo's notifications unsettled, or a check of HQ's
        standard unmet or unread as the connection page reads it, fails here,
        where fast runs it, before the demo's build."""

        with as_production():
            for seed, owner in seeds.each_built(first_glance.ESTATES):
                with self.subTest(seed=seed):
                    first_glance.settle(owner)
                for result in estate_security_checks(connection_catalog(principal=web_principal(owner))).results:
                    with self.subTest(seed=seed, check=result.check.id):
                        reading = result.reading
                        self.assertTrue(result.met, f"{result.check.label}: {reading.evidence or reading.unread}")
