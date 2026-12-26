"""Every command that takes a target opens its form with the one a link names
chosen, however far down the catalog, or says it does not act on it. What each
finding's presses open is walked with its rule (``test_finding_examples``)."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.application.markup_testing import elements, text
from hq.platform.application.report_testing import certificate_served
from hq.platform.core.testing import operator

from ..capabilities import capability_registry
from ..command_routes import command_url
from ..instances import taken_by
from ..projection import MAX_PAGE_SIZE

UNOFFERED = "cannot be used here"


def chosen(page) -> list[str]:
    return [option.attrs["value"] for option in elements(page, "option") if "selected" in option.attrs]


def _kind_for(spec) -> str:
    """A resource kind the command acts on: its own, or any declared kind."""

    query = dict(spec.target.query if spec.target else ())
    wanted = query.get("kind") or str(query.get("kinds", "")).split(",")[0]
    return str(wanted) if wanted else "adguard.rewrite"


class EveryTargetedCommandPreselectsTests(TestCase):
    """The capability side of the contract, for every command, not a sample."""

    def setUp(self):
        self.client.force_login(operator())

    def test_a_target_past_the_first_page_is_chosen_for_every_resource_command(self):
        # More than the largest page of declarations, all sorting before the
        # target, so only a form that fetches the linked one can offer it.
        ManagedResource.objects.bulk_create(
            ManagedResource(
                key=f"a-{index:03}",
                kind="adguard.rewrite",
                spec={"domain": f"h{index}.example.com", "answer": "192.0.2.1"},
            )
            for index in range(MAX_PAGE_SIZE + 1)
        )
        commands = [spec for spec in capability_registry() if spec.subject_resource == "infrastructure" and spec.target]
        self.assertTrue(commands)
        for spec in commands:
            kind = _kind_for(spec)
            if kind not in PROVIDERS:
                continue
            key = f"z-{kind.replace('.', '-')}"
            way = taken_by(spec.name)
            ManagedResource.objects.get_or_create(key=key, kind=kind, defaults={"spec": {}})
            if way is not None:
                # A workflow's press is offered while its step is the person's:
                # a certificate's renewal, once it is inside its window.
                due = certificate_served(not_after=(timezone.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
                ManagedResource.objects.filter(key=key).update(status=due)
            with self.subTest(command=spec.name):
                # A workflow's press opens from the link its step builds.
                url = way.press_url(key, spec.name, key) if way is not None else command_url(spec.name, key)
                response = self.client.get(url)

                self.assertEqual(response.status_code, 200)
                self.assertIn(key, chosen(response))
                self.assertNotContains(response, UNOFFERED)

    def test_a_target_the_command_does_not_act_on_is_said_not_silently_dropped(self):
        response = self.client.get(command_url("tailnet.policy.remove_empty_groups", "no-such-thing"))

        self.assertIn(f"no-such-thing {UNOFFERED}", text(response))
