"""Tests for the agent pause switch."""

from unittest import mock

from django.db import DatabaseError
from django.test import TestCase
from django.urls import reverse

from hq.platform.application.plugin_testing import form_keyed
from hq.platform.core.models import AgentAccess, AuditLog
from hq.platform.core.testing import operator

from ..agent_access import SET_AGENT_ACCESS, agents_paused
from ..security import OPERATOR_CAPABILITIES, Capability, Principal


def _said():
    return [event.message for event in AuditLog.objects.filter(object_type="Agent access").order_by("id")]


def _denials() -> int:
    return AuditLog.objects.filter(action=AuditLog.Action.DENIED, metadata__capability=SET_AGENT_ACCESS).count()


class StateTests(TestCase):
    def test_a_fresh_deployment_allows_agents(self):
        self.assertFalse(AgentAccess.objects.exists())
        self.assertFalse(agents_paused())

    def test_an_unreadable_switch_refuses_agents(self):
        with mock.patch.object(AgentAccess.objects, "filter", side_effect=DatabaseError("locked")):
            self.assertTrue(agents_paused())


class SwitchTests(TestCase):
    def setUp(self):
        self.user = operator(self.client, "op")

    def _set(self, paused: str):
        return self.client.post(
            reverse("agent_access"), form_keyed({"paused": paused}), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )

    def test_pausing_holds_and_is_attributed(self):
        self._set("1")

        self.assertTrue(agents_paused())
        event = AuditLog.objects.get(object_type="Agent access")
        self.assertEqual(event.message, "Agents paused")
        self.assertEqual(event.user, self.user)
        self.assertEqual(event.metadata["operation"], SET_AGENT_ACCESS)

    def test_an_operator_without_the_grant_is_refused_with_the_reason(self):
        lacking = Principal("op", "web", OPERATOR_CAPABILITIES - {Capability.GOVERN_AGENTS})
        with mock.patch("hq.platform.application.web_writes.web_principal", return_value=lacking):
            refused = self._set("1")

        self.assertEqual(refused.status_code, 403)
        self.assertIn(b"govern_agents", refused.content)
        self.assertFalse(agents_paused())
        self.assertEqual(_denials(), 1)

    def test_a_double_click_on_pause_stays_paused(self):
        self._set("1")
        self._set("1")

        self.assertTrue(agents_paused())
        self.assertEqual(_said(), ["Agents paused"])

    def test_the_menu_shows_the_state_and_asks_for_the_other_one(self):
        page = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn('name="paused" value="1"', page)

        self._set("1")

        page = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn('name="paused" value="0"', page)
