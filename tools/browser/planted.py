"""A planted browser finding."""

from typing import override

from hq.platform.core.tests.browser.serving import NONCE
from tools.browser.gate import BrowserGate
from tools.browser.reading import probe
from tools.browser.widths import WIDE


class PlantedBrowserTests(BrowserGate):
    scripted = True

    @classmethod
    @override
    def render(cls):
        return {
            "planted": probe(f'<script defer src="/planted.js" nonce="{NONCE}"></script>'),
            "planted.js": 'function plant() { throw new Error("planted finding"); }\nplant();\n',
        }

    def test_planted_finding(self):
        self.open("planted", WIDE)
        self.kept_the_policy()
