"""What the estate is due, as the calendar titles it: each says what runs out."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.platform.application.report_testing import certificate_served

from ..calendar_sources import certificate_events, registration_events
from ..certificate_renewal import Certificate
from ..estate import Expiry

SUBJECT = "example.com"
TODAY = date(2026, 10, 14)


def _estate() -> SimpleNamespace:
    """One domain with every shape of certificate and registration the
    estate holds: renewed by HQ or missed by its issuer, auto-renewing or not,
    or not known."""

    expires = timezone.now() + timedelta(days=40)
    return SimpleNamespace(
        renewals=(
            Certificate(
                ManagedResource(
                    key="example-cert",
                    kind="tls.certificate",
                    spec={"certificate_name": SUBJECT, "domains": [SUBJECT]},
                    status=certificate_served(not_after=expires.isoformat()),
                )
            ),
        ),
        missed=(Expiry(subject=SUBJECT, source="Example CA", expires=expires),),
        registrations=(
            Expiry(subject=SUBJECT, source="Example Registrar", expires=expires, auto_renew=True),
            Expiry(subject=SUBJECT, source="Example Registrar", expires=expires, auto_renew=False),
            Expiry(subject=SUBJECT, source="Example Registrar", expires=expires),
        ),
    )


class ExpiryTitleTests(TestCase):
    def test_each_title_names_its_subject_and_what_of_it_runs_out(self):
        with mock.patch("hq.platform.application.calendar_sources.estate_reading", _estate):
            titled = {
                "certificate": certificate_events.__wrapped__(TODAY, TODAY),
                "registration": registration_events.__wrapped__(TODAY, TODAY),
            }
        for what, events in titled.items():
            self.assertTrue(events, f"no {what} on the calendar")
            for event in events:
                with self.subTest(what=what, title=event.title):
                    self.assertIn(SUBJECT, event.title)
                    self.assertIn(what, event.title)
