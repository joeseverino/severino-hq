"""How a name is said, told from an address, and spelled as the controller spells it."""

import json
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, tag

from hq.domains.control_plane.names import is_hostname, normalized_hostname, organization_name
from hq.domains.control_plane.provider_adapters.cloudflare import normalized_record_content
from hq.domains.control_plane.providers import PROVIDERS


class NameTests(SimpleTestCase):
    def test_an_organization_is_said_without_its_legal_suffix(self):
        for raw, said in (
            ("Example Registrar, Inc.", "Example Registrar"),
            ("Example Hosting LLC", "Example Hosting"),
            ("Example GmbH", "Example"),
            # "Co" inside a word is no suffix, and a name that is only one stays.
            ("Comcast Cable", "Comcast Cable"),
            ("Inc", "Inc"),
            ("", ""),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(organization_name(raw), said)

    def test_an_address_is_not_a_hostname(self):
        for name, named in (
            *((address, False) for address in ("192.0.2.10", "198.51.100.7.", "2001:db8::1", "[2001:db8::1]")),
            *((name, True) for name in ("Example.COM.", "localhost", "192-0-2-10.example.net", "10.example")),
        ):
            with self.subTest(name=name):
                self.assertEqual(is_hostname(name), named)

    @tag("source")
    def test_a_record_is_spelled_as_the_controller_spells_it(self):
        """A record the two spell differently is matched by one and reported as
        drifted by the other, so both read these cases (the controller's half
        is ``TestNormalizationMatchesTheSharedCases``)."""

        cases = Path(settings.BASE_DIR) / "controller/providers/testdata/cloudflare-normalization.json"
        for case in json.loads(cases.read_text(encoding="utf-8")):
            with self.subTest(case["case"]):
                self.assertEqual(normalized_hostname(case["name"]), case["want_name"])
                self.assertEqual(normalized_record_content(case["record_type"], case["content"]), case["want_content"])
                # Identity is what adoption and the zone view match a live record by.
                spec = {"zone": "Example.COM.", **{key: case[key] for key in ("record_type", "name", "content")}}
                self.assertEqual(
                    PROVIDERS["cloudflare.dns_record"].identity(spec),
                    ("example.com", case["want_name"], case["record_type"], case["want_content"]),
                )
