"""Real-browser layout checks, run by the browser:* tasks (`mise run browser`).

No module here matches Django's default test*.py discovery, so the plain suite
needs neither Playwright nor a browser, and this package imports nothing. `mise
run browser` runs it, and so does `mise run check`. Imports point down:
widths, the probes, then survey, reading and the gate, then the stress estate
and the layout rules, then the tests that run them. What HQ's own tests and
pages read too (the component catalog, the selectors, the served origin, the
shares, the estate's pages) is `hq.platform.core.tests.browser`, which the
image ships.

Pages render through their real views over synthetic example.* data: the
example estate (core/example_estate/), the same estate with crowding laid on
top (core/tests/crowding.py, its pages in core/tests/test_browser_fixtures.py),
and every list filled with the longest values its model holds
(core/tests/test_browser_derived_fixtures.py), then load in a browser whose
every request is answered locally: nothing here can reach a real endpoint. Assertions are
invariants rather than pixels, so a page can change and still pass as long as
it stays readable.

Every CSS selector the checks use is in SELECTORS
(hq/platform/core/tests/browser/selectors.py), and reaches the page through
its ``css``, which fails where one matches nothing on a page expected to hold
it. JavaScript in the probes queries by tag only.
"""
