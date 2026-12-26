"""tools/source_scans.py finds each kind of reachable endpoint, and passes an example of one."""

from django.test import SimpleTestCase, tag

from tools.source_scans import endpoint_findings


@tag("source")
class SourceScanCaseTests(SimpleTestCase):
    def test_a_reachable_endpoint_is_found_and_an_example_or_a_version_passes(self):
        text = "\n".join(
            (
                "host = 93.184.215.14",
                "key = ssh-ed25519 AAAA" + "C3NzaC1lZDI1NTE5AAAAIExampleExampleExample",
                "url = https://nas.homelab/",
                "peer = [2606:4700::6810:84e5]:41641",
                "fixture = 192.0.2.10 203.0.113.5 10.0.0.1 nas.invalid config.homelab.toml",
                "fixture = [2001:db8::24]:41641 fd7a:115c:a1e0::1 at 2026:12:30",
                "version = 1.2.300.4, see section-3.1.3.7, short ssh-ed25519 AAAAC3Nza",
            )
        )
        self.assertEqual([line for line, _ in endpoint_findings(text)], [1, 4, 2, 3])
