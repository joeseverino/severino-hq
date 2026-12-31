"""A trial, dropped once read: where WebKit's time goes after a resize on this machine.

Each way of drawing one long list is resized across the same widths. The run's
ledger says, for each, the seconds until the resize is answered, until the page
is laid out, until two frames have come, and how much of that wait the page's
own thread was idle for (its 10 ms timer kept running)."""

import os
from time import perf_counter

from tools.browser.layout import LayoutBrowserTests
from tools.browser.probes.settle import SETTLE
from tools.browser.widths import NARROWEST, viewport

LEDGER = "Frame trial, WebKit after a resize"
PAGE = "derived/expenses/list"
FLAT = "*, *::before, *::after { box-shadow: none !important; }"
READ = """async () => {
  const began = performance.now();
  document.body.getBoundingClientRect();
  const laid = performance.now();
  let ticks = 0;
  const timer = setInterval(() => { ticks += 1; }, 10);
  await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
  clearInterval(timer);
  return [laid - began, performance.now() - laid, ticks * 10];
}"""


class FrameTrialTests(LayoutBrowserTests):
    scripted = True
    traced = False
    opens = (PAGE,)

    def test_where_a_resize_spends(self):
        by_cpu = self.browser.browser_type.launch(env={**os.environ, "WEBKIT_SKIA_ENABLE_CPU_RENDERING": "1"})
        self.addCleanup(by_cpu.close)
        usual = self.browser
        for way, browser, css in (
            ("1 as it is", usual, ""),
            ("2 with no box-shadow", usual, FLAT),
            ("3 painted by the CPU", by_cpu, ""),
            ("4 as it is, again", usual, ""),
        ):
            self.browser = browser
            self.start()
            self.open(PAGE, NARROWEST)
            self.page.evaluate(SETTLE)
            if css:
                self.lay_css(css)
            for width in range(NARROWEST, 1361, 40):
                began = perf_counter()
                self.page.set_viewport_size(viewport(width))
                resized = perf_counter() - began
                laid, framed, idle = (ms / 1000 for ms in self.page.evaluate(READ))
                for part, seconds in (
                    ("a resize answered", resized),
                    ("b laid out", laid),
                    ("c two frames", framed),
                    ("d of c, thread idle", idle),
                ):
                    self.spent(LEDGER, f"{way}: {part}", seconds, f"at {width}px")
        self.browser = usual
