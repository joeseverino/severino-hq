"""How the gates run probes on a page: a probe page of markup, and many probes in one trip."""

from functools import cache

from django.conf import settings
from django.utils.text import Truncator
lazy from django.template import Context, Template
lazy from playwright.sync_api import TimeoutError as BrowserTimeout

from hq.platform.core.tests.browser.serving import NONCE

# A probe page: a table drawn through the table tags, as a template draws one,
# with the stylesheet and the table script.
_PROBE_PAGE = """{% load table_tags stylesheet_tags %}<!doctype html><html lang="en"><head>
<meta charset="utf-8"><title>Example</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
{% stylesheets %}
<script defer src="{{ static }}js/tables.js" nonce="{{ nonce }}"></script>
</head><body><main>"""


def probe(markup, **values):
    """``markup``, in the table tags, as a page. ``values`` are what it
    prints: a template's literal is already marked safe, so a filter that
    holds a name (``breakable``) would pass it as it is."""

    return Template(_PROBE_PAGE + markup + "</main></body></html>").render(
        Context({"static": settings.STATIC_URL, "nonce": NONCE, "csp_nonce": NONCE, **values})
    )


class ProbeThrew(Exception):
    """A probe threw in the page, so its rule could not be judged."""


@cache
def _in_one_trip(sources):
    """One function that runs each probe in turn, each on its own, and says
    what each returned or threw and the milliseconds it took in the page:
    ``[[true, value, ms] | [false, error, ms], ...]``. A round trip to the
    page costs milliseconds, a probe often less, so a probe's cost is read
    where it runs, for the run's ledger (``BrowserGate.spent``). Each probe
    leaves the view where it found it: one that adds and removes markup can
    move the scroll as the page reflows, and every probe after it would read
    another part of the page."""

    # axe and contrast run the same large program with different arguments.
    # Send each program once, still calling and timing every check in order.
    index = {source: at for at, source in enumerate(dict.fromkeys(sources))}
    probes = ",\n".join(f"({source})" for source in index)
    return f"""async (args) => {{
  const programs = [{probes}];
  const probes = {[index[source] for source in sources]}.map(at => programs[at]);
  const out = [];
  const [x, y] = [scrollX, scrollY];
  for (let at = 0; at < probes.length; at += 1) {{
    const began = performance.now();
    try {{ out.push([true, await probes[at](args[at])]); }}
    catch (error) {{ out.push([false, String(error)]); }}
    out[at].push(performance.now() - began);
    if (scrollX !== x || scrollY !== y) scrollTo(x, y);
  }}
  return out;
}}"""


# Where a page keeps the promise a function it was handed returned, for the wait on it.
_PENDING = "globalThis[Symbol.for('hq.pending')]"


def bounded(page):
    """``page.evaluate``, any promise its function returns waited on within the context's timeout.

    Playwright's ``evaluate`` waits on that promise with no bound, so a page
    that never settles it (a frame that never comes, a face that never
    loads) holds its test, busy, until the job's timeout. The promise is
    kept in the page and waited on by ``wait_for_function``, which races it
    against the timeout, and its ``TimeoutError`` fails the test where it
    waited, naming what it waited on. A function that returns a value runs
    in the one call, as Playwright runs it: ``wait_for_function`` runs its
    function again once a navigation replaces the page, which would repeat
    a press that follows a link. Each answer is wrapped in a list, so a falsy
    one is never read as "not yet". ``source`` is a function or an
    expression, as Playwright takes either: a function is called with
    ``arg``."""

    evaluate = page.evaluate

    def bounded_evaluate(source, arg=None):
        said = evaluate(
            f"(arg) => {{ let out = ({source}); if (typeof out === 'function') out = out(arg);"
            f" if (typeof out?.then !== 'function') return [out]; {_PENDING} = out; return null; }}",
            arg,
        )
        if said is not None:
            return said[0]
        try:
            handle = page.wait_for_function(f"() => {_PENDING}.then((out) => [out])")
        except BrowserTimeout as late:
            waited = Truncator(" ".join(source.split())).chars(160)
            raise BrowserTimeout(f"{late.message.rstrip('.')} waiting on {waited}") from None
        try:
            return handle.json_value()[0]
        finally:
            handle.dispose()

    return bounded_evaluate


def _probe(probe):
    return probe if isinstance(probe, tuple) else (probe, None)


def taken(outcome):
    """A probe's value, or what it threw raised as ProbeThrew; a timed
    outcome's milliseconds are left out."""

    returned, value = outcome[:2]
    if not returned:
        raise ProbeThrew(value)
    return value
