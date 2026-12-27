"""How the tailnet policy is read: whom it admits, and what its page marks."""

import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from hq.domains.control_plane.observations.tailscale import TailnetDeviceRecord
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.testing import SignedInTestCase, connection

from .. import tailnet
from ..inventory_testing import store
from ..machines import Machine
from ..security import cli_principal
from ..tailnet import policy as read_policy
from ..tailnet_context import tailnet_context


def policy(**record):
    store("tailscale.policy", {"record": "policy", **record})


class ReadPolicyTests(SignedInTestCase):
    def test_the_tailnet_page_marks_a_setting_with_a_problem_and_a_tag_nothing_wears(self):
        connection("tailscale", "example-tailnet")
        policy(
            settings={"devicesApprovalOn": False},
            grants=[{"src": ["*"], "dst": ["*"]}],
            tags=[{"name": "tag:server", "owners": []}, {"name": "tag:spare", "owners": []}],
        )
        store("tailscale.device", {"name": "example-host", "tags": ["tag:server"]})
        store("host.tailnet_lock", {"record": "lock", "enabled": False})

        found = tailnet_context(principal=cli_principal())

        self.assertEqual(
            found.problems,
            {"New devices": reverse("control_plane:findings") + "?rule=devices-join-without-approval"},
        )
        self.assertEqual({row.tag.name: row.unworn for row in found.tags}, {"tag:server": False, "tag:spare": True})

    def test_access_rules_written_as_acls_are_read_from_the_document(self):
        rules = [
            {"action": "accept", "src": ["group:admins"], "dst": ["tag:server:22"]},
            {"action": "accept", "src": ["autogroup:member"], "dst": ["tag:web:443"]},
        ]
        policy(document=json.dumps({"acls": rules}))
        self.assertEqual(read_policy().acls, tuple(rules))

        policy(document="{ not json", grants=[{"src": ["*"], "dst": ["*"]}])
        self.assertEqual((len(read_policy().grants), read_policy().acls), (1, ()))

    def test_funnel_is_said_only_once_the_reading_says(self):
        for record, said in (
            ({"funnel": []}, "Off: no node has the funnel attribute"),
            ({"funnel": ["autogroup:member", "tag:web"]}, "Allowed for autogroup:member, tag:web"),
            ({}, None),
        ):
            with self.subTest(**record):
                policy(grants=[{"src": ["*"], "dst": ["*"], "ip": ["*"]}], **record)
                self.assertEqual(dict(read_policy().facts).get("Funnel"), said)

    def test_a_device_whose_key_never_expires_is_told_from_one_whose_expiry_was_read(self):
        """The record asserts the setting, so a sweep that left it out would confirm it for no device."""

        rebuilt = PROVIDERS["tailscale.device"].record_spec
        expiring = TailnetDeviceRecord(name="example-device", key_expires="2026-12-01T00:00:00Z")

        self.assertIs(rebuilt(expiring)["key_expiry_disabled"], False)
        self.assertIs(rebuilt(TailnetDeviceRecord(name="forever"))["key_expiry_disabled"], True)


class TrustedNetworksWidthTests(TestCase):
    def test_a_wide_trusted_range_is_excused_only_where_the_policy_admits_named_devices(self):
        for reach, excused in (
            ({443: ("example-mac", "tag:admin"), 22: ("example-mac",)}, True),
            ({443: ("example-mac",), 8080: ("*",)}, False),
            ({443: ("autogroup:member",)}, False),
            # An unknown never silences the finding.
            ({}, False),
        ):
            device = tailnet.Device.model_validate(
                {
                    "name": "hq-box",
                    "addresses": ["100.64.0.5"],
                    "reach": [{"port": port, "who": who} for port, who in reach.items()],
                }
            )
            with (
                self.subTest(reach=reach),
                mock.patch.object(tailnet, "own_machine", return_value=Machine("hq-box", presence=device)),
            ):
                self.assertEqual(tailnet._policy_admits_only_named(), excused)
