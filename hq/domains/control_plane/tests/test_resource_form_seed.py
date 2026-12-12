"""A record's edit form, opened by a press that names what to mark."""

import json

from django.test import TestCase
from django.urls import reverse

from hq.platform.core.testing import declare, operator


class EditFormSeedTests(TestCase):
    def setUp(self):
        operator(self.client)
        declare(
            "example-box-dns",
            "portainer.container",
            {
                "host": "example-box",
                "name": "dns",
                "connection_ref": "example-portainer",
                "by_design": {"own-network": "It answers DNS at the machine's address."},
            },
        )

    def test_a_check_marked_intended_joins_those_its_declaration_holds(self):
        url = reverse("control_plane:edit", args=["example-box-dns"])

        response = self.client.get(url, {"by_design": json.dumps({"not-root": ""})})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].initial["by_design"],
            {"own-network": "It answers DNS at the machine's address.", "not-root": ""},
        )
