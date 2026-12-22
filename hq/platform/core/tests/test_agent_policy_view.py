"""The agents page's save through the policy capability."""

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.models import CapabilityRule
from hq.platform.application.capability_policy import Rule, field_name
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AgentIdentity
from hq.platform.core.testing import operator


class PolicyRefusalTests(TestCase):
    """A save that is refused, whole or in part, is said over the rules' tables, on the page it was sent from."""

    def setUp(self):
        operator(self.client, "op")
        AgentIdentity.objects.create(client_id="example-agent", granted=["read", "delete_projects"])

    def save(self, rules):
        return self.client.post(reverse("agent_policy"), form_keyed(rules))

    def test_a_rule_that_could_not_change_is_said_beside_the_ones_that_did(self):
        response = self.save(
            {
                field_name("example-agent", "project.delete"): Rule.DENY,
                field_name("example-agent", "example.retired"): Rule.DENY,
            }
        )

        self.assertEqual(response.status_code, 400)
        (refused,) = response.context["form"].non_field_errors()
        self.assertIn("example.retired", refused)
        self.assertEqual(CapabilityRule.objects.get().rule, Rule.DENY)
